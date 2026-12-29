"""Offline examples of single-page projection and downstream set membership."""

import unittest
from unittest.mock import patch

from evoagent.diff_parser import parse_unified_diff
from evoagent.review.commit_files import _single_page_reader, incomplete_file_sets


READER = """async function names(ref, client) {
  const {data: commit} = await client.rest.repos.getCommit({ref});
  return commit.files.map((file) => file.filename);
}"""

BATCH = """async function keep(paths, commits, api) {
  const groups = await Promise.all(commits.map((item) => names(item.sha, api)));
  const selected = new Set(groups.flat());
  return paths.filter((path) => selected.has(path));
}"""


def check(source, path="files.mjs"):
    lines = source.splitlines()
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
    parsed = parse_unified_diff(diff + "".join("+" + row + "\n" for row in lines))
    with patch("evoagent.review.commit_files.read_repository_source", return_value=source):
        return incomplete_file_sets(".", parsed)


class CommitFileTests(unittest.TestCase):
    def test_equivalent_arrow_parameters_and_data_bindings(self):
        for reader in (
            READER,
            READER.replace("(file)", "file"),
            READER.replace("async function names(ref, client) {", "const names = async (ref, client) => {"),
            READER.replace("data: commit", "data").replace("commit.files", "data.files"),
            READER.replace("{data: commit}", "reply").replace("commit.files", "reply.data.files"),
        ):
            with self.subTest(reader=reader):
                self.assertEqual(_single_page_reader(reader), "names")

    def test_flattened_batches_and_direct_or_named_return(self):
        for caller in (
            BATCH,
            BATCH.replace("return paths", "const kept = paths").replace("\n}", "\n  return kept;\n}"),
            BATCH.replace("new Set(groups.flat())", "groups.flat()").replace("selected.has", "selected.includes"),
            BATCH.replace("const selected = new Set(groups.flat());",
                          "const selected = new Set();\n  for (const group of groups) {\n"
                          "    for (const path of group) { selected.add(path); }\n  }"),
            BATCH.replace("return paths.filter((path) => selected.has(path));",
                          "return paths.filter(\n    (path) => selected.has(path)\n  );"),
        ):
            with self.subTest(caller=caller):
                source = READER + "\n" + caller
                findings = check(source)
                self.assertEqual(len(findings), 1)
                self.assertIn("301", findings[0].test)
                self.assertIn("paths.filter", source.splitlines()[findings[0].line - 1])

    def test_guarded_ambiguous_or_disconnected_paths_do_not_report(self):
        source = READER + "\n" + BATCH
        for other in (
            source.replace("{ref}", "{ref, page: 2}"),
            source.replace("{ref}", "{ref, ...opts}"),
            source.replace("file.filename", "unrelated.filename"),
            source.replace("return commit.files", "if (commit.files.length >= 300) return all(); return commit.files"),
            source.replace("names(item.sha", "pages(item.sha"),
            source.replace("paths, commits, api", "paths, commits, api, names"),
            source.replace("groups.flat()", "all.flat()"),
            source.replace("new Set(", "newSet("),
            source.replace("await Promise", "awaitPromise"),
            source.replace("return paths", "selected.clear(); return paths"),
            source.replace("return paths", "if (truncated) return paths; return paths"),
            source.replace("selected.has(path)", "selected.has(other)"),
            source.replace("return paths", "// return paths"),
        ):
            with self.subTest(other=other):
                self.assertEqual(check(other), [])

    def test_error_only_fallback_and_batch_loop_do_not_cover_successful_truncation(self):
        source = """async function fetchNames(client, rev) {
  try {
    const id = normalize(rev);
    const {data} = await client.repos.getCommit({ref: id});
    return data.files ? data.files.map(f => f.filename) : [];
  } catch (err) { throw err; }
}
export async function choose(api, commits, paths) {
  if (!commits.length) return {files: paths};
  const selected = new Set();
  try {
    for (let i = 0; i < commits.length; i += 4) {
      const chunk = commits.slice(i, i + 4);
      const pages = await Promise.all(chunk.map(c => fetchNames(api, c.sha)));
      for (const group of pages) {
        for (const name of group) { selected.add(name); }
      }
    }
  } catch (err) { return {files: paths}; }
  const kept = paths.filter(f => selected.has(f));
  return {files: kept, total: commits.length};
}"""
        self.assertEqual([row.line for row in check(source)], [20])
        for variant in (
            source.replace("for (const group", "if (pages.some(p => p.length >= 300)) return paths; for (const group"),
            source.replace("try {\n    for", "try {\n    if (skip) return paths; for"),
            source.replace("const kept", "selected.clear(); const kept"),
            source.replace("files: kept", "files: paths"),
            source.replace("return {files: kept", "return {files: kept, files: paths"),
        ):
            self.assertEqual(check(variant), [])
