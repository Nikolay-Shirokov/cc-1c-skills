// adapter.mjs v1.1 — переводчик событий плагина OpenCode в вызовы хуков набора и обратно
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Не знает ни SDK OpenCode, ни путей: processInput хуков ({ guard, suggester }) передаёт index.js.
// Логика решений не дублируется — вызывается тот же processInput, что и у хуков Claude Code,
// поэтому изменения хуков подхватываются без правки плагина.
//
// Соответствие событий:
//   PreToolUse  (Edit|Write|MultiEdit)       → оценка прав, action "edit"
//   PostToolUse (Read|Edit|Write|MultiEdit)  → tool.execute.after
//
// Путь файла берётся из resources оценки прав: он считается от каталога сессии и приходит
// единообразно для edit, write и patch — в отличие от входа каждого инструмента.
// Никогда не бросает исключений: ошибка плагина не должна мешать правке.

import { resolve as resolvePath } from 'node:path';

const EDIT_ACTION = 'edit';
const READ_TOOL = 'read';
const EDIT_TOOLS = new Set(['edit', 'write', 'patch']);
// Страховка от записей вызовов, до которых execute.after не дошёл (сессия прервана).
const MAX_PENDING_CALLS = 500;

// Поле hookSpecificOutput из JSON хука на stdout; '' — если хук промолчал.
function readHookField(stdout, field) {
  try {
    const value = JSON.parse(stdout)?.hookSpecificOutput?.[field];
    return typeof value === 'string' ? value : '';
  } catch {
    return '';
  }
}

// Дописывает текст к результату инструмента — его видит модель.
function appendToToolResult(event, text) {
  const result = event.result ?? {};
  const content = typeof result.content === 'string'
    ? [{ type: 'text', text: result.content }]
    : Array.isArray(result.content) ? [...result.content] : [];
  content.push({ type: 'text', text });
  event.result = { ...result, content };
}

// Создаёт обработчики двух событий плагина.
// guard и suggester — processInput хуков support-guard и skill-suggester;
// throttleDirectory — каталог файлов-меток троттлинга подсказок (см. skill-suggester.mjs);
// reportError — куда отдать проглоченную ошибку (по умолчанию в журнал).
export function createHookHandlers({ guard, suggester }, { throttleDirectory, reportError = console.error }) {
  // id вызова инструмента → { filePaths, sessionDirectory, warning }
  const pendingByCall = new Map();

  // Оценка прав перед вызовом инструмента: защита от правки «на замке» (support-guard).
  // Меняет event.effect на "deny" и пишет причину в event.message; в режиме warn пропускает
  // правку и запоминает предупреждение — его модель получит вместе с результатом.
  function onPermissionEvaluate(event, sessionDirectory) {
    try {
      const filePaths = (event.resources ?? [])
        .map((resource) => resolvePath(sessionDirectory, String(resource)));
      if (!filePaths.length) return;

      // Без id вызова (оценка прав от стороннего инструмента) защита тоже работает —
      // предупреждению режима warn просто некуда прицепиться.
      const callID = event.source?.id;
      let pending = null;
      if (callID) {
        pending = pendingByCall.get(callID);
        if (!pending) {
          if (pendingByCall.size >= MAX_PENDING_CALLS) {
            const oldest = pendingByCall.keys().next().value;
            if (oldest) pendingByCall.delete(oldest);
          }
          pending = { filePaths: [], sessionDirectory, warning: '' };
          pendingByCall.set(callID, pending);
        }
        for (const filePath of filePaths) {
          if (!pending.filePaths.includes(filePath)) pending.filePaths.push(filePath);
        }
        pending.sessionDirectory = sessionDirectory;
      }
      if (event.action !== EDIT_ACTION) return;

      const decision = guard({
        tool_name: 'Edit',
        tool_input: { file_edits: filePaths.map((filePath) => ({ file_path: filePath })) },
        cwd: sessionDirectory,
        session_id: event.sessionID,
      });
      const denyReason = readHookField(decision.stdout, 'permissionDecisionReason');
      if (denyReason) {
        event.effect = 'deny';
        event.message = denyReason;
      } else if (decision.stderr && pending) {
        pending.warning = pending.warning || decision.stderr.trim();
      }
    } catch (error) {
      reportError(error); // ошибка защиты не должна мешать правке
    }
  }

  // После вызова инструмента: подсказка навыка (skill-suggester) и предупреждение режима warn.
  function onToolExecuteAfter(event) {
    try {
      const pending = pendingByCall.get(event.id);
      pendingByCall.delete(event.id);
      if (!pending || event.status !== 'completed') return;

      const notices = [];
      if (pending.warning) notices.push(pending.warning);
      // Чтение ведёт на *-info, правка — на навык-мутатор; как и сам хук, смотрим первый файл.
      const hookToolName = event.tool === READ_TOOL ? 'Read'
        : EDIT_TOOLS.has(event.tool) ? 'Edit' : null;
      if (hookToolName) {
        const suggestion = suggester({
          tool_name: hookToolName,
          tool_input: { file_path: pending.filePaths[0] },
          cwd: pending.sessionDirectory,
          session_id: event.sessionID,
        }, { throttleDir: throttleDirectory });
        const nudge = readHookField(suggestion.stdout, 'additionalContext');
        if (nudge) notices.push(nudge);
      }
      if (notices.length) appendToToolResult(event, notices.join('\n'));
    } catch (error) {
      reportError(error); // подсказка — лучшее усилие
    }
  }

  return { onPermissionEvaluate, onToolExecuteAfter };
}
