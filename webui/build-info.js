// Records which sources a WebUI bundle was built from.
//
// After webpack emits, dist/build-info.json holds a fingerprint of the
// build inputs listed in build-inputs.json and the SHA-256 of every emitted
// file. scripts/webui_build_info.py recomputes both, so staging and release
// verification reject a bundle that is stale or was altered.

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const REPO_ROOT = path.resolve(__dirname, '..');
const MANIFEST = 'build-info.json';

function sha256(data) {
  return crypto.createHash('sha256').update(data).digest('hex');
}

function walk(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return walk(full);
    return entry.isFile() ? [full] : [];
  });
}

function posix(relative) {
  return relative.split(path.sep).join('/');
}

function sourceFingerprint() {
  const inputs = JSON.parse(
    fs.readFileSync(path.join(__dirname, 'build-inputs.json'), 'utf8'),
  );
  const files = new Map();
  for (const file of [...inputs.files, inputs.openapi]) {
    const full = path.join(REPO_ROOT, file);
    if (!fs.existsSync(full)) {
      throw new Error(`WebUI build input is missing: ${file}`);
    }
    files.set(file, fs.readFileSync(full));
  }
  for (const dir of inputs.directories) {
    for (const full of walk(path.join(REPO_ROOT, dir))) {
      files.set(posix(path.relative(REPO_ROOT, full)), fs.readFileSync(full));
    }
  }
  const digest = crypto.createHash('sha256');
  for (const name of [...files.keys()].sort()) {
    digest.update(`${name}\0${sha256(files.get(name))}\n`);
  }
  return { fingerprint: digest.digest('hex'), inputs: files.size };
}

class BuildInfoPlugin {
  apply(compiler) {
    compiler.hooks.afterEmit.tap('BuildInfoPlugin', () => {
      const outDir = compiler.options.output.path;
      const assets = {};
      for (const full of walk(outDir).sort()) {
        const name = posix(path.relative(outDir, full));
        if (name !== MANIFEST) assets[name] = sha256(fs.readFileSync(full));
      }
      const { fingerprint, inputs } = sourceFingerprint();
      const info = {
        version: 1,
        source_fingerprint: fingerprint,
        inputs,
        assets,
      };
      fs.writeFileSync(
        path.join(outDir, MANIFEST),
        `${JSON.stringify(info, null, 2)}\n`,
      );
    });
  }
}

module.exports = { BuildInfoPlugin, sourceFingerprint };
