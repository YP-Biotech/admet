"""The command registry: the console and CLI parsers, the HTTP description and the job's script derive
from one typed function per command."""

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal
from unittest import mock

from admet import rig_commands
from admet.kernel import commands
from admet.kernel.commands import Command, Numbers, Source, Steps, Triple, parameters_of


def sample(ctx, job: Annotated[str, "the job's id"], text: str = "", *,
           steps: Annotated[Steps | None, "the steps"] = None, at: Triple = (1.0, 2.0, 3.0), hold: float = 10.0,
           count: int = 3, method: Literal["caps", "outline"] = "caps", record: bool = True,
           pick: Numbers | None = None, script: Source | None = None):
    return {"job": job, "text": text, "steps": steps, "hold": hold}


def sample_command(**given):
    return Command("sample", sample, "a sample", parameters=parameters_of(sample), **given)


def parser_for(*found):
    parser = argparse.ArgumentParser(prog="t")
    sub = parser.add_subparsers(dest="command", required=True)
    for item in found:
        item.add_parser(sub)
    return parser


class SignatureTests(unittest.TestCase):
    def test_each_annotation_becomes_a_parameter_of_its_kind(self):
        found = {p.name: p for p in parameters_of(sample)}
        self.assertEqual({name: p.kind for name, p in found.items()},
                         {"job": "str", "text": "str", "steps": "steps", "at": "triple", "hold": "float", "count": "int",
                          "method": "choice", "record": "bool", "pick": "ints", "script": "source"})
        self.assertEqual([name for name, p in found.items() if p.positional], ["job", "text"])
        self.assertEqual([name for name, p in found.items() if p.required], ["job"])
        self.assertEqual([name for name, p in found.items() if p.optional], ["steps", "pick", "script"])
        self.assertEqual((found["job"].help, found["job"].flag, found["hold"].flag, found["method"].choices),
                         ("the job's id", "JOB", "--hold", ("caps", "outline")))

        def bad(ctx, x: dict):
            pass

        with self.assertRaisesRegex(TypeError, "no command argument of type"):
            parameters_of(bad)

    def test_the_parser_derived_from_the_signature_takes_the_command_line(self):
        found = sample_command()
        parser = parser_for(found)
        args = parser.parse_args(["sample", "J", "--steps", "1,2,3;4,5,6", "--no-record", "--pick", "2-4,7",
                                  "--method", "outline", "--at", "7,8,9", "--count", "2"])
        self.assertEqual(found.given(args), {"job": "J", "steps": [(1.0, 2.0, 3.0), (4.0, 5.0, 6.0)], "record": False,
                                             "pick": [2, 3, 4, 7], "method": "outline", "at": (7.0, 8.0, 9.0), "count": 2})
        self.assertEqual(found.given(parser.parse_args(["sample", "J", "typed", "--record"])), {"job": "J", "text": "typed"})
        self.assertEqual(found.usage, "sample JOB [TEXT]")
        for argv, said in ((["sample", "J", "--steps", "1,2"], "a step is three values, oil,m1,m2, not '1,2'"),
                           (["sample", "J", "--hold", "x"], "argument --hold: not 'x'"),
                           (["sample", "J", "--method", "fast"], "argument --method: one of caps, outline, not 'fast'"),
                           (["sample", "J", "--pick", "a"], "a number or a range like 2-4, not 'a'"),
                           (["sample"], "required: JOB")):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                parser.parse_args(argv)
            self.assertIn(said, err.getvalue())
        shown = parser_for(found)._subparsers._group_actions[0].choices["sample"].format_help()
        self.assertIn("--hold HOLD", shown)
        self.assertIn("(default 10)", shown)
        self.assertIn("--record, --no-record", shown)
        self.assertIn("(default on)", shown)

    def test_one_of_is_a_required_choice_between_flags(self):
        def either(ctx, *, pressures: Steps | None = None, flows: Steps | None = None):
            pass

        found = Command("either", either, parameters=parameters_of(either), one_of=("pressures", "flows"))
        parser = parser_for(found)
        self.assertEqual(found.given(parser.parse_args(["either", "--flows", "1,2,3"])), {"flows": [(1.0, 2.0, 3.0)]})
        for argv in (["either"], ["either", "--flows", "1,2,3", "--pressures", "1,2,3"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(argv)
        for bad in ({}, {"pressures": [[1, 2, 3]], "flows": [[1, 2, 3]]}):
            with self.assertRaisesRegex(ValueError, "either takes one of --pressures, --flows"):
                found.validate(bad)

    def test_validation_from_json_coerces_the_values_and_says_what_is_wrong(self):
        found = sample_command()
        valid = found.validate({"job": "J", "steps": [[1, 2, 3]], "hold": "5", "pick": [2, 3], "at": [4, 5, 6],
                                "record": False, "method": "caps", "count": 2.0, "script": "print(1)"})
        self.assertEqual(valid, {"job": "J", "steps": [(1.0, 2.0, 3.0)], "hold": 5.0, "pick": [2, 3], "at": (4.0, 5.0, 6.0),
                                 "record": False, "method": "caps", "count": 2, "script": "print(1)"})
        for bad, said in (({"steps": [[1, 2]]}, "sample needs JOB"),
                          ({"job": "J", "steps": [[1, 2]]}, "sample: --steps: a step is three values"),
                          ({"job": "J", "nope": 1}, "sample takes no argument nope"),
                          ({"job": "J", "method": "x"}, "sample: --method: one of caps, outline, not 'x'"),
                          ({"job": "J", "record": "yes"}, "sample: --record: true or false"),
                          ({"job": "J", "hold": "x"}, "sample: --hold: not 'x'"),
                          ({"job": "J", "pick": ["a"]}, "sample: --pick: ")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, said):
                found.validate(bad)
        self.assertEqual(found(SimpleNamespace(), job="J", steps=[[1, 2, 3]])["steps"], [(1.0, 2.0, 3.0)])

    def test_the_job_s_script_is_one_line_calling_the_command_and_describe_is_for_http(self):
        found = sample_command()
        self.assertEqual(found.job_script(found.validate({"job": "J", "steps": [[1, 2, 3]], "record": False})),
                         "RESULT = command('sample', job='J', steps=[(1.0, 2.0, 3.0)], record=False)\n")
        described = found.describe()
        self.assertEqual((described["name"], described["job"], described["needs"], described["usage"]),
                         ("sample", True, None, "sample JOB [TEXT]"))
        by_name = {p["name"]: p for p in described["parameters"]}
        self.assertEqual(by_name["steps"], {"name": "steps", "flag": "--steps", "type": "steps", "help": "the steps",
                                            "required": False, "positional": False, "optional": True, "default": None,
                                            "text": "o,m1,m2;o,m1,m2"})
        self.assertEqual((by_name["at"]["default"], by_name["method"]["choices"], by_name["job"]["required"]),
                         ([1.0, 2.0, 3.0], ["caps", "outline"], True))
        json.dumps(described)

    def test_a_source_is_a_file_s_text_on_the_command_line_and_text_over_http(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "newtest.py"
        script.write_text("RESULT = 1\n")
        found = sample_command()
        parsed = found.given(parser_for(found).parse_args(["sample", "J", "--script", str(script)]))["script"]
        self.assertEqual((str(parsed), parsed.path), ("RESULT = 1\n", str(script)))
        self.assertEqual(found.validate({"job": "J", "script": "RESULT = 2"})["script"], "RESULT = 2")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            parser_for(found).parse_args(["sample", "J", "--script", str(script) + ".missing"])
        self.assertIn("no file", err.getvalue())


class RegistryTests(unittest.TestCase):
    def test_the_built_in_commands_their_needs_and_the_help_lines(self):
        self.assertEqual(list(commands.COMMANDS), ["stepped", "reference", "wash", "setup", "view", "run", "status",
                                                   "jobs", "sessions", "cancel", "estop", "continue"])
        self.assertEqual({c.name for c in commands.commands(job=True)}, {"stepped", "reference", "wash", "setup", "view", "run"})
        self.assertEqual({c.name: c.needs for c in commands.commands()},
                         {"stepped": "rig", "reference": "rig", "wash": "rig", "setup": "rig", "view": "rig", "run": None,
                          "status": None, "jobs": None, "sessions": None, "cancel": None, "estop": None, "continue": None})
        self.assertEqual(commands.get("stepped").one_of, ("pressures", "flows"))
        lines = commands.help_lines(lambda c: c.needs is None)
        self.assertTrue(lines[0].startswith("  stepped ") and lines[0].endswith("(needs the rig: not on this kernel)"))
        self.assertIn("  continue JOB [TEXT]", "\n".join(lines))
        self.assertTrue(lines[-1].startswith("  COMMAND --help"))
        with self.assertRaisesRegex(ValueError, "no command 'frobnicate'"):
            commands.get("frobnicate")
        with self.assertRaisesRegex(ValueError, "needs is one of"):
            commands.command("x", needs="laser")

    def test_steps_numbers_and_triples_from_text_or_sequences(self):
        self.assertEqual(commands.steps("790,410,520; 790,360,470"), [(790.0, 410.0, 520.0), (790.0, 360.0, 470.0)])
        self.assertEqual(commands.steps([[1, 2, 3]]), [(1.0, 2.0, 3.0)])
        self.assertEqual(commands.triple("300,80,80"), (300.0, 80.0, 80.0))
        self.assertEqual(commands.numbers("2,3-5, 9"), [2, 3, 4, 5, 9])
        self.assertEqual(commands.numbers([1, "2"]), [1, 2])
        for text, said in (("790,410", "a step is three values"), ("", "no steps given"), (";", "no steps given")):
            with self.assertRaisesRegex(ValueError, said):
                commands.steps(text)
        with self.assertRaisesRegex(ValueError, "three values"):
            commands.triple("1,2")
        with self.assertRaisesRegex(ValueError, "no numbers given"):
            commands.numbers(",")

    def test_the_rig_commands_map_the_command_line_to_rig_commands(self):
        ctx = SimpleNamespace(keep_video=False)
        with mock.patch.object(rig_commands, "stepped", return_value={"ok": 1}) as run:
            result = commands.get("stepped")(ctx, pressures=[[790, 410, 520]], hold=5, record=False, collect=[1],
                                             keep_video=True)
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(run.call_args.args, (ctx, [(790.0, 410.0, 520.0)]))
        self.assertEqual(run.call_args.kwargs, {"mode": "pressure", "hold_s": 5.0, "qc_method": "caps", "label": "stepped",
                                                "record": False, "guards": True, "collect": [1]})
        self.assertTrue(ctx.keep_video)
        with mock.patch.object(rig_commands, "stepped", return_value={}) as run:
            commands.get("stepped")(ctx, flows=[[300, 40, 40]], method="outline", guards=False)
        self.assertEqual((run.call_args.args[1], run.call_args.kwargs["mode"], run.call_args.kwargs["qc_method"],
                          run.call_args.kwargs["guards"], run.call_args.kwargs["collect"]),
                         ([(300.0, 40.0, 40.0)], "flow", "outline", False, None))
        with mock.patch.object(rig_commands, "reference", return_value={}) as run:
            commands.get("reference")(ctx, hold=20, record=False)
        self.assertEqual(run.call_args.kwargs, {"hold_s": 20.0, "qc_method": "caps", "label": "reference", "record": False,
                                                "guards": True})
        with mock.patch.object(rig_commands, "wash", return_value={}) as run:
            commands.get("wash")(ctx, ipa=[200, 60, 60], dry_s=90)
        self.assertEqual(run.call_args.kwargs, {"ipa_flows": (200.0, 60.0, 60.0), "ipa_s": 60.0,
                                                "dry_pressures": (2000.0, 2000.0, 2000.0), "dry_s": 90.0})
        with mock.patch.object(rig_commands, "session_setup", return_value={}) as run:
            commands.get("setup")(ctx, prime=[80, 40, 40], camera=False, budget=[5000, 1000, 1000])
        self.assertEqual(run.call_args.kwargs, {"prime_flows": (80.0, 40.0, 40.0), "reference_flows": (300.0, 40.0, 40.0),
                                                "reference_s": 15.0, "position_min": 10.0, "roi_min": 10.0,
                                                "prime_timeout_s": 600.0, "camera": False, "camera_check": True,
                                                "budget": (5000.0, 1000.0, 1000.0)})
        with mock.patch.object(rig_commands, "view", return_value={}) as run:
            commands.get("view")(ctx, minutes=2)
        self.assertEqual(run.call_args.kwargs, {"minutes": 2.0, "qc_method": "caps"})

    def test_the_console_and_the_cli_parse_a_typed_line_alike(self):
        from admet.agent import console_parser
        from admet.app import build_parser

        console, cli = console_parser(), build_parser()
        for argv in (["stepped", "--pressures", "790,410,520;790,360,470", "--hold", "5", "--label", "s"],
                     ["stepped", "--flows", "300,40,40", "--method", "outline", "--no-record", "--collect", "1"],
                     ["wash", "--ipa", "200,60,60", "--dry-s", "90"], ["view", "--minutes", "2", "--method", "outline"],
                     ["setup", "--prime", "80,40,40", "--no-camera-check", "--budget", "5000,1000,1000"],
                     ["reference", "--hold", "20", "--no-record", "--no-guards", "--keep-video"],
                     ["sessions", "--limit", "3"], ["continue", "abc", "31,21,36"], ["cancel"]):
            found = commands.get(argv[0])
            self.assertEqual(found.given(console.parse_args(argv)), found.given(cli.parse_args(["exec", *argv])), argv)
        self.assertEqual(commands.get("setup").given(cli.parse_args(["exec", "setup", "--session", "etrack", "--no-camera"])),
                         {"camera": False})

    def test_a_job_s_namespace_has_rig_and_command_and_run_runs_a_script_in_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = rig_commands.Context(SimpleNamespace(), Path(tmp.name))
        names = commands.namespace(ctx)
        self.assertEqual(set(names), {"__name__", "service", "out", "check", "budget", "wait_for_user", "RESULT", "rig",
                                      "command"})
        self.assertIs(names["out"], ctx.out)
        self.assertTrue(callable(names["rig"].stepped))
        with self.assertRaisesRegex(ValueError, "status is not a job command"):
            names["command"]("status")
        with self.assertRaisesRegex(ValueError, "stepped takes one of"):
            names["command"]("stepped", hold=1)
        self.assertEqual(commands.get("run")(ctx, script="RESULT = out.name + str(budget)", keep_video=True),
                         Path(tmp.name).name + "None")
        self.assertTrue(ctx.keep_video)
        self.assertEqual(commands.get("run").job_script({"script": "print(1)\n", "keep_video": True}), "print(1)\n")


if __name__ == "__main__":
    unittest.main()
