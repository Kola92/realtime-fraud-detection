// Fails unless Node is 22.x at 22.22.3 or later, the floor Angular 22.3 sets (package.json
// engines; step 8b review, change 5).
const [major, minor, patch] = process.versions.node.split('.').map(Number);
const ok = major === 22 && (minor > 22 || (minor === 22 && patch >= 3));
if (!ok) {
  console.error(`Node ${process.version} is not 22.x at 22.22.3 or later`);
  process.exit(1);
}
console.log(`Node ${process.version} meets 22.22.3 or later on 22.x`);
