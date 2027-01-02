// Fixture for `run.mjs deck`: templates + an own page with a script (slide.import + steps).
export const theme = { accent: '#2f9fd8' };
export default [
  { layout: 'title', kicker: 'web-test', title: 'Проверка HTML-колоды', speech: 'Проверка колоды.' },
  {
    layout: 'cards', title: 'Две карточки',
    cards: [{ title: 'Первая', items: ['пункт'] }, { title: 'Вторая', items: ['пункт'] }],
    steps: [{ show: 0, speech: 'Первая.' }, { show: 1, speech: 'Вторая.' }],
  },
  {
    html: '<div class="box">start</div><div class="p">Подпись</div>',
    css: '.box{position:absolute;left:200px;top:300px;width:600px;height:200px;display:flex;align-items:center;justify-content:center;font-size:48px;background:#eee}.p{position:absolute;left:200px;top:560px;font-size:40px}',
    script: 'tests/web-test/_slides/deck-script.js',
    steps: [{ show: '.box', speech: 'Бокс.' }, { show: '.p', speech: 'Подпись.' }],
  },
];
