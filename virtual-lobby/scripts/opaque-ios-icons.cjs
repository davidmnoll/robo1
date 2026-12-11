// App Store Connect requires RGB app icons even when every RGBA pixel is opaque.
const {readFileSync, writeFileSync} = require('node:fs');
const {PNG} = require('pngjs');
for (const path of process.argv.slice(2)) {
  const image = PNG.sync.read(readFileSync(path));
  const rgb = PNG.sync.write(image, {
    colorType: 2,
    bgColor: {red: 156, green: 232, blue: 204},
  });
  writeFileSync(path, rgb);
}
