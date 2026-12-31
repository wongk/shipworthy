// Runs the tests closest to the commits after <commit>, plus the test files named, with the repo's own picker, runner
// and Docker database: the changed tests, the guards, and each picked test at most NEAR imports from a changed file. The
// repo's `pnpm test:proof` runs every pick, at any distance, and whole suites for a changed setting.
//
// Run from the worktree root: node --import tsx/esm tests_since.mjs <commit> [test file ...]
// Prints each lane's command and output, `Tests since <commit>: N files, F failed, M not run`, and the `Not proven:` list
// in test:proof's form. Exit 0: all passed. 1: some did not, or the run stopped. 4: the picker could not answer, or the
// repo's modules are not the ones this was written for; no test ran.
import { spawnSync } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";

const CANNOT = 4;
const NEAR = 1;
const root = process.cwd();
const [since, ...again] = process.argv.slice(2);
const started = Date.now();
const lint = (name) => import(pathToFileURL(path.join(root, "scripts/lint", name)).href);

function read(command, args) {
  const run = spawnSync(command, args, {
    cwd: root,
    encoding: "utf8",
    maxBuffer: 256 * 1024 * 1024,
    stdio: ["ignore", "pipe", "inherit"],
  });
  if (run.status !== 0) {
    throw new Error(`${command} ${args[0]} exited ${run.status}`);
  }
  return run.stdout;
}

async function selection() {
  const proof = await lint("run-test-proof.ts");
  const { requiredTests, testsNothingRuns } = await lint("test-proof-guards.ts");
  const { SELECTOR_LAUNCHER } = await lint("test-proof-selection.ts");
  const { runTestFiles } = await lint("test-proof-lanes.ts");
  const { isUnpassed } = await lint("test-proof-block.ts");
  const parts = read("git", ["diff", "--name-status", "--no-renames", "-z", `${since}..HEAD`]).split("\0");
  const changed = [];
  for (let i = 0; i + 1 < parts.length; i += 2) {
    changed.push({ path: parts[i + 1], removed: parts[i] === "D" });
  }
  let tests = [];
  if (changed.length > 0) {
    const reply = JSON.parse(read(process.execPath, [SELECTOR_LAUNCHER, "--json", "--changed-since", since]));
    // Throws when the reply does not answer the whole change. A branch cut before product-repo #18 has the check
    // under its older name (ISS-14 U8, U9).
    (proof.selectedTests ?? proof.directImporterTests)([reply]);
    const near = (reply.tier1.rows ?? []).filter(({ hop }) => hop <= NEAR);
    tests = [...new Set(near.map(({ test_path: file }) => file))];
  }
  const wrappers = proof.testWrappers(tests, root);
  const required = [...requiredTests(changed), ...again];
  const wanted = [...tests, ...wrappers.map(({ wrapper }) => wrapper), ...required, ...testsNothingRuns(changed)];
  const files = [...proof.filesInHead(wanted, root)].sort();
  return {
    run: async () => {
      if (files.length === 0) {
        return [];
      }
      const ran = await runTestFiles(files, new Set(required), undefined, undefined, []);
      return proof.withoutWrapped(Array.isArray(ran) ? ran : ran.entries, wrappers); // a list before #18
    },
    isUnpassed,
  };
}

let picked;
try {
  picked = await selection();
} catch (error) {
  process.stderr.write(`cannot pick the tests since ${since}: ${error instanceof Error ? error.message : error}\n`);
  process.exit(CANNOT);
}
try {
  const entries = await picked.run();
  const bad = entries.filter(picked.isUnpassed);
  const failed = bad.filter(({ outcome }) => outcome === "failed").length;
  process.stdout.write(`\nTests since ${since}: ${entries.length} files, ${failed} failed, ${bad.length - failed} not run\n`);
  if (bad.length > 0) {
    const lines = bad.map(({ outcome, path: file, reason }) => `- ${outcome} ${file}${reason === undefined ? "" : ` (${reason})`}`);
    process.stdout.write(`\nNot proven:\n${lines.join("\n")}\n`);
    process.exitCode = 1;
  }
} catch (error) {
  process.stderr.write(`${error instanceof Error ? error.message : error}\n`);
  process.exitCode = 1;
}
process.stdout.write(`Total test proof time: ${Math.round((Date.now() - started) / 1000)}s\n`);
