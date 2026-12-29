"""Receiver-specific call and effect evidence for JavaScript and TypeScript."""

import unittest

from evoagent.review.flow import build_flow


class ReceiverFlowTests(unittest.TestCase):
    def test_paired_field_operations_stay_in_the_bounded_verification_window(self):
        index = build_flow({
            "app.ts": "import {service} from './service';\nclass View {\n  onReady() {\n"
                      "    later(() => {\n      service.start();\n"
                      + "      render();\n" * 25 + "    });\n  }\n}",
            "service.ts": "class Service {\n  start() {\n    this.counter = 0;\n"
                          "    this.handles.add(\n      stream.watch(onEvent)\n    );\n"
                          + "    setup();\n" * 30 + "  }\n  close() {\n    this.handles.clear();\n  }\n}\n"
                          "export const service = new Service();",
        })
        evidence = list(index.sites("app.ts", 5))
        self.assertTrue({("service.ts", n) for n in (2, 4, 5, 38, 39)}.issubset(evidence[:9]), evidence[:9])
        self.assertIn(("app.ts", 5), list(index.sites("service.ts", 39)))
        self.assertTrue(all(len(neighbors) <= 24 for neighbors in index.links.values()))

    def test_imported_instance_reaches_subscription_and_matching_cleanup(self):
        target = "src/lib/feed.ts"
        caller = "src/views/ui.ts"
        source = (
            "class Feed {\n"
            "  private handles = [];\n"
            "  start(channel) {\n"
            "    this.handles.push(\n"
            "      channel.listen(update)\n"
            "    );\n"
            "  }\n"
            "  stop() {\n"
            "    this.handles.forEach(drop => drop());\n"
            "  }\n"
            "}\n"
            "class Other {\n"
            "  start() { this.handles.push(0); }\n"
            "  stop() { this.handles.clear(); }\n"
            "}\n"
            "export const feed = new Feed();\n"
        )
        for module in ("../lib/feed", "~lib/feed", "@/lib/feed"):
            with self.subTest(module=module):
                index = build_flow({
                    caller: f"import {{feed as updates}} from '{module}';\n"
                            "onRefresh(() => {\n  updates.start(channel);\n});",
                    target: source, "src/other/feed.ts": source,
                })
                evidence = list(index.sites(caller, 3))
                for line in (3, 4, 5, 8, 9):
                    self.assertIn((target, line), evidence)
                self.assertIn((caller, 3), list(index.sites(target, 9)))
                self.assertNotIn((target, 13), evidence)
                self.assertNotIn((target, 14), evidence)
                self.assertNotIn("src/other/feed.ts", dict(evidence))

    def test_typed_parameters_local_construction_and_this_calls_reach_the_correct_method(self):
        source = (
            "export default class Queue {\n"
            "  write() {\n"
            "    this.flush();\n"
            "  }\n"
            "  flush() {\n"
            "    persist();\n"
            "  }\n"
            "}\n"
        )
        for path, use in (
            ("view.ts", "import type Writer from './store';\nfunction run(writer: Writer) {\n  writer.write();\n}"),
            ("view.ts", "import Writer from './store';\nconst writer: Writer = get();\nwriter.write();"),
            ("view.js", "import Writer from './store';\nconst writer = new Writer();\nwriter.write();"),
            ("view.ts", "import Writer from './store';\nclass View { writer: Writer;\n run(){ this.writer.write(); } }"),
        ):
            with self.subTest(use=use):
                index = build_flow({path: use, "store.ts": source})
                evidence = list(index.sites(path, 3))
                for line in (2, 3, 5, 6):
                    self.assertIn(("store.ts", line), evidence)

    def test_default_js_instance_import_resolves_named_constructor_from_a_different_module(self):
        index = build_flow({
            "client.js": "import queue from './instance';\nqueue.flush();",
            "instance.js": "import {Store as Backing} from './store';\nexport default new Backing();",
            "store.js": "export class Store {\n  flush() {\n    persist();\n  }\n}",
        })
        self.assertIn(("store.js", 3), list(index.sites("client.js", 2)))

    def test_callback_returned_by_setup_and_invoked_in_a_different_method(self):
        index = build_flow({
            "client.js": "import {listener} from './service';\nlistener.start();",
            "service.js": "class Listener {\n  start() {\n    this.release = watch();\n  }\n"
                          "  close() {\n    this.release?.();\n  }\n}\nexport const listener = new Listener();",
        })
        self.assertIn(("service.js", 6), list(index.sites("client.js", 2)))

    def test_unknown_shadowed_or_ambiguous_receivers_stay_local(self):
        source = "export class Job {\n  start(){ work(); }\n}\nexport const task = new Job();"
        for before, call, extra in (
            ("import {task} from './jobs';", "other.start();", {}),
            ("import {task} from './jobs';", "function outer(task) { return () => task.start(); }", {}),
            ("import {task} from './jobs';", "function f(){ const task = other; task.start(); }", {}),
            ("import {task} from './jobs';", "task.start();", {"jobs.js": source}),
            ("import {task} from './jobs';", "task.start();", {"jobs.ts": source.replace("export const", "const")}),
            ("import type {task} from './jobs';", "task.start();", {}),
            ("import type {Job} from './jobs';", "const job = new Job(); job.start();", {}),
            ("import {Job} from './jobs';", "Job.start();", {}),
            ("import {Job} from './jobs';", "function f(x: Job) { x = other; x.start(); }", {}),
            ("import {Job} from './jobs';", "function f(x: Job | Other) { x.start(); }", {}),
            ("import {Job} from './jobs';", "function f(x: Job) { return x => x.start(); }", {}),
            ("import {Job} from './jobs';", "function f(Job) { const task = new Job(); task.start(); }", {}),
            ("import {Job} from './jobs';", "function f() { class Job {} const task = new Job(); task.start(); }", {}),
            ("import {Job} from './jobs';", "function f() { class Job { run(){ this.start(); } } }", {}),
            ("import {task} from './jobs';", "// task.start()\nconst s = 'task.start()';", {}),
        ):
            with self.subTest(call=call, before=before, extra=extra):
                index = build_flow({"jobs.ts": source, "ui.ts": before + "\n" + call, **extra})
                self.assertFalse(any(site[0].startswith("jobs.") for site in index.sites("ui.ts", 2)))
