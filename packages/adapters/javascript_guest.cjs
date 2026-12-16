// Run with the workspace's Node.js runtime, module paths and current directory.
const fs = require("node:fs")
const {createRequire} = require("node:module")
const {code, inputs} = JSON.parse(fs.readFileSync(0, "utf8"))
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const run = new AsyncFunction("inputs", "fs", "PptxGenJS", "require", code)
run(inputs, fs, require("pptxgenjs"), createRequire(process.cwd()+"/workpal.cjs")).catch(error => {
  console.error(error)
  process.exitCode = 1
})
