// web-test cli/credentials v1.0 — start/run credential sources
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

export const USER_ENV = 'WEB_TEST_USER';
export const PASSWORD_ENV = 'WEB_TEST_PASSWORD';

/**
 * Per-field precedence: explicit flag > environment. An empty env value is still a value
 * (an empty password is legitimate); validation belongs to the caller.
 */
export function resolveCredentials({ user, password, env = process.env } = {}) {
  const userFromEnv = env[USER_ENV];
  const passwordFromEnv = env[PASSWORD_ENV];
  return {
    user: user !== undefined ? user : userFromEnv,
    password: password !== undefined ? password : passwordFromEnv,
    userSource: user !== undefined ? '--user=' : (userFromEnv !== undefined ? USER_ENV : null),
    passwordSource: password !== undefined
      ? '--password=' : (passwordFromEnv !== undefined ? PASSWORD_ENV : null),
  };
}

/** Remove credentials from the environment before any child process inherits it. */
export function clearCredentialEnv(env = process.env) {
  delete env[USER_ENV];
  delete env[PASSWORD_ENV];
}
