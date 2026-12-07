// Fake secret provider for tests/web-test/_secrets/check.mjs.
// argv[2] — mode, argv[3..] — arguments after the provider contract's `{ref}` substitution.
const mode = process.argv[2];
const args = process.argv.slice(3);

switch (mode) {
  case 'ok': process.stdout.write('s3cr3t\n'); break;
  case 'lf': process.stdout.write('v\n'); break;
  case 'crlf': process.stdout.write('v\r\n'); break;
  case 'spaces': process.stdout.write('  a b  \n'); break;
  case 'inner': process.stdout.write('a\nb\n'); break;
  case 'two': process.stdout.write('a\n\n'); break;
  case 'empty': break;
  case 'fail':
    process.stdout.write('LEAK\n');
    process.stderr.write('LEAK-ERR\n');
    process.exit(3);
    break;
  case 'timeout': setTimeout(() => {}, 60000); break;
  case 'echo': process.stdout.write(args[0] + '\n'); break;
  case 'args': process.stdout.write(args.join('|') + '\n'); break;
  case 'flood': process.stdout.write('x'.repeat(2 * 1024 * 1024)); break;
  default: process.exit(2);
}
