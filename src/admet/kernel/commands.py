"""The command registry: one typed function per command, and from its signature the console and CLI
parsers, the HTTP description and the job it runs as.

``@command(name, needs=..., help=...)`` registers a function whose first parameter is its context
(the job's Context for a job command, the kernel for a service command) and whose other parameters
are the command's arguments: ``int``, ``float``, ``str``, ``bool`` (``--flag/--no-flag``),
``Literal[...]`` choices, ``Triple`` (three numbers, ``o,m1,m2``), ``Steps`` (``o,m1,m2;o,m1,m2``),
``Numbers`` (``2,3-5``), ``Source`` (a file's text, given as its path) and ``X | None``. Parameters
before ``*`` are positional on the command line, those after it flags; ``Annotated[type, "help"]``
carries a parameter's help. A job command becomes the one-line script
``RESULT = command("name", arg=value, ...)``, run with ``rig`` and the rest of a job's namespace;
a service command runs at once on the kernel and ``show`` turns its result into console lines.
"""

from __future__ import annotations

import argparse
import inspect
import types
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, get_args, get_origin, get_type_hints

Triple = tuple[float, float, float]
Steps = list[Triple]
Numbers = list[int]
QC = Literal["caps", "outline"]
NEEDS = ("rig", "camera")


class Source(str):
    """A file's text: the command line takes the file's path (kept as ``path``), HTTP the text."""

    path: str = ""


# -- argument kinds --------------------------------------------------------------------------------
def triple(text: Any) -> Triple:
    """Three numbers, oil,m1,m2, from text or a sequence."""
    values = tuple(float(v) for v in (text.split(",") if isinstance(text, str) else text))
    if len(values) != 3:
        raise ValueError(f"three values, oil,m1,m2, not {text!r}")
    return values


def steps(text: Any) -> Steps:
    """Steps of three values from text like o,m1,m2;o,m1,m2, or a sequence of them."""
    parts = [p for p in (p.strip() for p in text.split(";")) if p] if isinstance(text, str) else list(text)
    if not parts:
        raise ValueError("no steps given")
    found = []
    for part in parts:
        try:
            found.append(triple(part))
        except ValueError:
            raise ValueError(f"a step is three values, oil,m1,m2, not {part!r}") from None
    return found


def numbers(text: Any) -> Numbers:
    """Whole numbers from text like 2,3-5 (ranges included), or a sequence of them."""
    if not isinstance(text, str):
        return [int(v) for v in text]
    found: list[int] = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        first, dash, last = part.partition("-")
        try:
            found.extend(range(int(first), int(last or first) + 1) if dash else [int(first)])
        except ValueError:
            raise ValueError(f"a number or a range like 2-4, not {part!r}") from None
    if not found:
        raise ValueError("no numbers given")
    return found


def source(text: Any) -> Source:
    """The text of the file TEXT names (what the command line gives); text already is on HTTP."""
    path = Path(str(text))
    if not path.is_file():
        raise ValueError(f"no file {text}")
    found = Source(path.read_text(encoding="utf-8"))
    found.path = str(path)
    return found


KINDS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {   # kind: (from text, from JSON)
    "int": (int, int), "float": (float, float), "str": (str, str), "triple": (triple, triple),
    "steps": (steps, steps), "ints": (numbers, numbers), "source": (source, str),
}


def _kind(hint: Any) -> tuple[str, tuple[Any, ...], bool]:
    """A parameter's kind, its choices and whether None is allowed, from its type hint."""
    optional = False
    if get_origin(hint) in (types.UnionType, typing.Union):
        inner = [a for a in get_args(hint) if a is not type(None)]
        if len(inner) != 1:
            raise TypeError(f"a command argument is one type or that type | None, not {hint}")
        hint, optional = inner[0], True
    if hint is bool:
        return "bool", (), optional
    if get_origin(hint) is Literal:
        return "choice", tuple(get_args(hint)), optional
    if hint is int or hint is float or hint is str:
        return hint.__name__, (), optional
    if inspect.isclass(hint) and issubclass(hint, Source):
        return "source", (), optional
    if get_origin(hint) is tuple and get_args(hint) == (float, float, float):
        return "triple", (), optional
    if get_origin(hint) is list and get_args(hint) == (Triple,):
        return "steps", (), optional
    if get_origin(hint) is list and get_args(hint) == (int,):
        return "ints", (), optional
    raise TypeError(f"no command argument of type {hint}")


@dataclass(frozen=True)
class Parameter:
    name: str
    kind: str
    default: Any = inspect.Parameter.empty
    help: str = ""
    choices: tuple[Any, ...] = ()
    positional: bool = False
    optional: bool = False                          # None allowed

    @property
    def required(self) -> bool:
        return self.default is inspect.Parameter.empty

    @property
    def flag(self) -> str:
        return self.name.upper() if self.positional else "--" + self.name.replace("_", "-")

    def parse(self, text: str) -> Any:
        """The value the command line's TEXT means (argparse's type)."""
        try:
            return self.coerce(text, from_text=True)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    def coerce(self, value: Any, *, from_text: bool = False) -> Any:
        """VALUE as the parameter's type: from the command line's text, or from JSON."""
        if value is None and self.optional:
            return None
        if self.kind == "bool":
            if isinstance(value, bool):
                return value
            raise ValueError(f"true or false, not {value!r}")
        if self.kind == "choice":
            if value not in self.choices:
                raise ValueError(f"one of {', '.join(map(str, self.choices))}, not {value!r}")
            return value
        from_text_, from_json = KINDS[self.kind]
        try:
            return (from_text_ if from_text else from_json)(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(str(exc) if self.kind in ("triple", "steps", "ints", "source") else f"not {value!r}") from None

    def describe(self) -> dict[str, Any]:
        """The parameter for HTTP: its name, kind, default and help."""
        shown = {"name": self.name, "flag": self.flag, "type": self.kind, "help": self.help,
                 "required": self.required, "positional": self.positional, "optional": self.optional}
        if not self.required:
            shown["default"] = list(self.default) if isinstance(self.default, tuple) else self.default
        if self.choices:
            shown["choices"] = list(self.choices)
        if self.kind in TEXT_FORMS:
            shown["text"] = TEXT_FORMS[self.kind]
        return shown

    def add_to(self, parser: Any) -> None:
        """The parameter as an argument of PARSER (an ArgumentParser or a mutually exclusive group)."""
        shown = self.help
        if self.kind == "bool":
            shown = f"{shown} (default {'on' if self.default else 'off'})".strip()
            parser.add_argument(self.flag, action=argparse.BooleanOptionalAction, default=self.default, help=shown,
                                dest=self.name)
            return
        if not self.required and self.default is not None:
            shown = f"{shown} (default {_text(self.default)})".strip()
        given: dict[str, Any] = {"type": self.parse, "help": shown}
        if self.kind == "choice":
            given["choices"] = self.choices
        else:
            given["metavar"] = METAVARS.get(self.kind, self.flag if self.positional else self.name.upper())
        if self.positional:
            parser.add_argument(self.name, **given, **({} if self.required else {"nargs": "?", "default": self.default}))
        else:
            parser.add_argument(self.flag, dest=self.name, default=self.default, required=self.required, **given)


TEXT_FORMS = {"triple": "o,m1,m2", "steps": "o,m1,m2;o,m1,m2", "ints": "2,3-5", "source": "a file's path"}
METAVARS = {"triple": "o,m1,m2", "steps": '"o,m1,m2;..."', "ints": "N,N-M", "source": "FILE"}


def _text(value: Any) -> str:
    """A default as the command line would take it."""
    if isinstance(value, (tuple, list)):
        return ",".join(_text(v) for v in value)
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


# -- commands --------------------------------------------------------------------------------------
@dataclass
class Command:
    """A registered command: FUNCTION with its CONTEXT first, then PARAMETERS."""

    name: str
    function: Callable[..., Any]
    help: str = ""
    needs: str | None = None                            # rig | camera | None
    job: bool = True                                    # runs as a job, else at once on the kernel
    parameters: tuple[Parameter, ...] = ()
    one_of: tuple[str, ...] = ()                        # exactly one of these must be given
    show: Callable[[Any], list[str]] | None = None      # a service command's result as console lines
    script: Callable[[dict[str, Any]], str] | None = None   # the job's script from its arguments

    @property
    def usage(self) -> str:
        """The command with its positional arguments: ``continue JOB [TEXT]``."""
        words = [self.name] + [p.flag if p.required else f"[{p.flag}]" for p in self.parameters if p.positional]
        return " ".join(words)

    def parameter(self, name: str) -> Parameter:
        found = next((p for p in self.parameters if p.name == name), None)
        if found is None:
            raise ValueError(f"{self.name} has no argument {name!r}")
        return found

    def add_parser(self, sub: Any, *, help: str | None = None, **given: Any) -> argparse.ArgumentParser:
        """The command as a subparser of SUB (the subparsers action), each parameter an argument."""
        parser = sub.add_parser(self.name, help=self.help if help is None else help, description=self.help, **given)
        group = parser.add_mutually_exclusive_group(required=True) if self.one_of else None
        for parameter in self.parameters:
            parameter.add_to(group if parameter.name in self.one_of else parser)
        return parser

    def given(self, namespace: argparse.Namespace) -> dict[str, Any]:
        """The arguments NAMESPACE (parsed by add_parser) gives, defaults left out."""
        found = {}
        for parameter in self.parameters:
            value = getattr(namespace, parameter.name, parameter.default)
            if parameter.required or value != parameter.default:
                found[parameter.name] = value
        return found

    def validate(self, args: dict[str, Any]) -> dict[str, Any]:
        """ARGS (from JSON or Python values) as the command takes them; ValueError says what is wrong."""
        names = {p.name for p in self.parameters}
        if unknown := sorted(set(args) - names):
            raise ValueError(f"{self.name} takes no argument {', '.join(unknown)}")
        if missing := [p.flag for p in self.parameters if p.required and args.get(p.name) is None]:
            raise ValueError(f"{self.name} needs {', '.join(missing)}")
        if self.one_of:
            chosen = [n for n in self.one_of if args.get(n) is not None]
            if len(chosen) != 1:
                raise ValueError(f"{self.name} takes one of {', '.join(self.parameter(n).flag for n in self.one_of)}")
        valid = {}
        for name, value in args.items():
            parameter = self.parameter(name)
            try:
                valid[name] = parameter.coerce(value)
            except ValueError as exc:
                raise ValueError(f"{self.name}: {parameter.flag}: {exc}") from None
        return valid

    def job_script(self, args: dict[str, Any]) -> str:
        """The one-line script the job is, ARGS validated."""
        if self.script is not None:
            return self.script(args)
        given = "".join(f", {name}={value!r}" for name, value in args.items())
        return f"RESULT = command({self.name!r}{given})\n"

    def describe(self) -> dict[str, Any]:
        """The command for HTTP: name, help, needs, whether it is a job, its parameters."""
        return {"name": self.name, "help": self.help, "needs": self.needs, "job": self.job,
                "usage": self.usage, "one_of": list(self.one_of),
                "parameters": [p.describe() for p in self.parameters]}

    def __call__(self, context: Any, **args: Any) -> Any:
        return self.function(context, **self.validate(args))


COMMANDS: dict[str, Command] = {}


def command(name: str, *, needs: str | None = None, help: str = "", job: bool = True,
            one_of: tuple[str, ...] = (), show: Callable[[Any], list[str]] | None = None,
            script: Callable[[dict[str, Any]], str] | None = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register the decorated function as the command NAME; the function itself is returned."""
    if needs not in (None, *NEEDS):
        raise ValueError(f"needs is one of {', '.join(NEEDS)} or None, not {needs!r}")

    def register(function: Callable[..., Any]) -> Callable[..., Any]:
        COMMANDS[name] = Command(name, function, help or (function.__doc__ or "").strip().split("\n")[0], needs, job,
                                 parameters_of(function), tuple(one_of), show, script)
        return function

    return register


def parameters_of(function: Callable[..., Any]) -> tuple[Parameter, ...]:
    """The command's parameters from FUNCTION's signature, its first parameter (the context) left out."""
    hints = get_type_hints(function, include_extras=True)
    found = []
    for parameter in list(inspect.signature(function).parameters.values())[1:]:
        hint, note = hints.get(parameter.name, str), ""
        if get_origin(hint) is Annotated:
            hint, *notes = get_args(hint)
            note = " ".join(str(n) for n in notes)
        kind, choices, optional = _kind(hint)
        found.append(Parameter(parameter.name, kind, parameter.default, note, choices,
                               positional=parameter.kind is not inspect.Parameter.KEYWORD_ONLY, optional=optional))
    return tuple(found)


def get(name: str) -> Command:
    if name not in COMMANDS:
        raise ValueError(f"no command {name!r}")
    return COMMANDS[name]


def commands(*, job: bool | None = None) -> list[Command]:
    """The registered commands, the job commands or the service commands only when JOB is given."""
    return [c for c in COMMANDS.values() if job is None or c.job == job]


def add_parsers(sub: Any, **given: Any) -> dict[str, argparse.ArgumentParser]:
    """Every registered command as a subparser of SUB; the parsers by name."""
    return {c.name: c.add_parser(sub, **given) for c in commands()}


def help_lines(available: Callable[[Command], bool] = lambda c: True) -> list[str]:
    """One line per command, with its positional arguments and its help; a command this kernel
    cannot run (AVAILABLE says) is marked."""
    width = max(len(c.usage) for c in commands()) + 4
    lines = [f"  {c.usage:<{width}}{c.help}" + ("" if available(c) else f"  (needs the {c.needs}: not on this kernel)")
             for c in commands()]
    return lines + [f"  {'COMMAND --help':<{width}}a command's options"]


def namespace(context: Any) -> dict[str, Any]:
    """What a job's script sees: the rig's service, its folder, check(), the budget, wait_for_user(),
    ``rig`` (the built-in rig commands bound to the job) and ``command(name, **args)``."""
    from admet import rig_commands

    def run_command(name: str, **args: Any) -> Any:
        found = get(name)
        if not found.job:
            raise ValueError(f"{name} is not a job command")
        return found(context, **args)

    return {"__name__": "__job__", "service": context.service, "out": context.out, "check": context.check,
            "budget": context.budget, "wait_for_user": context.wait_for_user, "RESULT": None,
            "rig": rig_commands.bind(context), "command": run_command}


# -- the rig's commands, as jobs ---------------------------------------------------------------------
@command("stepped", needs="rig", help="steps of three pressures or flows, one recording, back to rest",
         one_of=("pressures", "flows"))
def stepped(ctx: Any, *,
            pressures: Annotated[Steps | None, 'mbar per step, oil,m1,m2: "790,410,520;790,360,470"'] = None,
            flows: Annotated[Steps | None, 'uL/min per step, oil,m1,m2: "300,40,40;300,60,60"'] = None,
            hold: Annotated[float, "s each step is held"] = 10.0,
            method: Annotated[QC, "live QC method"] = "caps",
            label: Annotated[str, "the recording's label"] = "stepped",
            record: Annotated[bool, "the camera and a recording"] = True,
            guards: Annotated[bool, "the run guards: the drift check (by pressure), the camera, frame rate, QC "
                                    "and fluidics checks"] = True,
            collect: Annotated[Numbers | None, "the steps whose droplets go to the CLEAN vessel, 1-based "
                                               "(2,3 or 2-3); the rest is WASTE"] = None,
            keep_video: Annotated[bool, "keep the video after its full analysis"] = False) -> dict[str, Any]:
    """Steps of three pressures (mbar) or flows (uL/min), each held, in one recording, back to rest."""
    from admet import rig_commands

    mode, given = ("flow", flows) if flows is not None else ("pressure", pressures)
    ctx.keep_video = keep_video
    return rig_commands.stepped(ctx, list(given or []), mode=mode, hold_s=hold, qc_method=method, label=label,
                                record=record, guards=guards, collect=collect)


@command("reference", needs="rig", help="the session's reference pressures held and recorded, back to rest")
def reference(ctx: Any, *,
              hold: Annotated[float, "s the reference is held"] = 30.0,
              method: Annotated[QC, "live QC method"] = "caps",
              label: Annotated[str, "the recording's label"] = "reference",
              record: Annotated[bool, "the camera and a recording"] = True,
              guards: Annotated[bool, "the run guards"] = True,
              keep_video: Annotated[bool, "keep the video after its full analysis"] = False) -> dict[str, Any]:
    from admet import rig_commands

    ctx.keep_video = keep_video
    return rig_commands.reference(ctx, hold_s=hold, qc_method=method, label=label, record=record, guards=guards)


@command("wash", needs="rig", help="IPA, wait for empty tubes, air to dry, then every channel at 0")
def wash(ctx: Any, *,
         ipa: Annotated[Triple, "IPA flows, uL/min, oil,m1,m2"] = (300.0, 80.0, 80.0),
         ipa_s: Annotated[float, "s of IPA"] = 60.0,
         dry: Annotated[Triple, "drying pressures, mbar"] = (2000.0, 2000.0, 2000.0),
         dry_s: Annotated[float, "s of drying"] = 120.0) -> dict[str, Any]:
    from admet import rig_commands

    return rig_commands.wash(ctx, ipa_flows=ipa, ipa_s=ipa_s, dry_pressures=dry, dry_s=dry_s)


@command("setup", needs="rig", help="the session: camera, priming, reference and rest pressures, the liquid budget")
def setup(ctx: Any, *,
          prime: Annotated[Triple, "priming flows, uL/min, oil,m1,m2"] = (100.0, 50.0, 50.0),
          reference: Annotated[Triple, "reference flows, uL/min"] = (300.0, 40.0, 40.0),
          reference_s: Annotated[float, "s the reference flows are held"] = 15.0,
          position_min: Annotated[float, "min the full-sensor window stays"] = 10.0,
          roi_min: Annotated[float, "min the region window stays"] = 10.0,
          prime_timeout_min: Annotated[float, "min each priming wait lasts"] = 10.0,
          camera: Annotated[bool, "the camera position and its check"] = True,
          camera_check: Annotated[bool, "the camera check after the reference"] = True,
          budget: Annotated[Triple | None, "the liquid in the reservoirs, uL, oil,m1,m2 (default: the kernel's "
                                           "current limits, edited in the setup's window)"] = None) -> dict[str, Any]:
    from admet import rig_commands

    return rig_commands.session_setup(ctx, prime_flows=prime, reference_flows=reference, reference_s=reference_s,
                                      position_min=position_min, roi_min=roi_min,
                                      prime_timeout_s=prime_timeout_min * 60, camera=camera,
                                      camera_check=camera_check, budget=budget)


@command("view", needs="rig", help="the chip at rest and a live window on the rig's screen")
def view(ctx: Any, *,
         minutes: Annotated[float, "min the window stays"] = 3.0,
         method: Annotated[QC, "live QC method"] = "caps") -> dict[str, Any]:
    from admet import rig_commands

    return rig_commands.view(ctx, minutes=minutes, qc_method=method)


@command("run", help="a Python script run as a job, with service, out, check, wait_for_user, rig and command",
         script=lambda args: str(args["script"]))
def run(ctx: Any, script: Annotated[Source, "the script, by its path"], *,
        keep_video: Annotated[bool, "keep the videos it records after their full analysis"] = False) -> Any:
    """The script run with a job's namespace; what it left in RESULT."""
    ctx.keep_video = keep_video
    names = namespace(ctx)
    exec(compile(script, "run.py", "exec"), names)
    return names.get("RESULT")


# -- the kernel's service commands, run at once ------------------------------------------------------
def show_status(status: dict[str, Any]) -> list[str]:
    budget = status["budget"]
    used = ", ".join(f"{name} {spent['used_ul']:g}/{spent['limit_ul']:g} uL" for name, spent in budget.items()
                     if isinstance(spent, dict))
    lines = [f"liquid used: {used} (budget from {budget.get('source') or 'default'})"
             + (f"; spent on {', '.join(budget['tripped'])}, jobs refused" if budget["tripped"] else "")
             + ("; paused" if budget.get("paused") else "")]
    found = status["session"]
    lines.append(f"session {found['id']} of {found['started_at']}: reference {found['reference_pressures']} mbar, "
                 f"rest {found['rest_final']} mbar" if found else "no session set up yet")
    job = status.get("job")
    lines.append((f"job {job['name']} ({job['id']}) {job['state']}" + (f", waits: {job['waiting']}" if job["waiting"] else ""))
                 if job else "no job runs")
    if status["queued"]:
        lines.append(f"{len(status['queued'])} job(s) queued")
    analysis = status["analysis"]
    under_way = analysis["current"]
    lines.append(f"analysis: {analysis['queued']} video(s) queued"
                 + (f"; {under_way['run']}/{under_way['video']} at {under_way['progress']:g}%"
                    + (" (paused)" if under_way["paused"] else "") if under_way else ""))
    return lines


@command("status", job=False, help="the liquid used, the session, the job under way, the analysis queue",
         show=show_status)
def status(agent: Any) -> dict[str, Any]:
    return agent.status()


def show_jobs(found: list[dict[str, Any]]) -> list[str]:
    return [f"  {job['id']} {job['name']:<20} {job['state']}" + (f", waits: {job['waiting']}" if job["waiting"] else "")
            + (f"  run {', '.join(job['runs'])}" if job.get("runs") else "") for job in found] or ["no jobs yet"]


@command("jobs", job=False, help="the last jobs and their state, with the run each recorded", show=show_jobs)
def jobs(agent: Any, *, limit: Annotated[int, "how many, the newest"] = 10) -> list[dict[str, Any]]:
    return [{"id": j.id, "name": j.name, "state": j.state, "waiting": j.waiting, "runs": list(j.runs)}
            for j in list(agent.jobs.values())[-limit:]]


def show_sessions(found: list[dict[str, Any]]) -> list[str]:
    return [f"  {s['id']:<10} {s['started_at']} {s['state']:<9} job {s['job_id']}  "
            f"reference {s['reference_pressures']} mbar  rest {s['rest_final']} mbar"
            + (f"  budget {s['details']['budget']} uL" if (s.get("details") or {}).get("budget") else "")
            + (f"  ({s['notes']})" if s.get("notes") else "") for s in found] or ["no sessions kept yet"]


@command("sessions", job=False, help="the session setups kept, newest first", show=show_sessions)
def sessions(agent: Any, *, limit: Annotated[int, "how many, the newest"] = 10) -> list[dict[str, Any]]:
    from admet.core.sessions import SessionStore

    return SessionStore.of(agent.service).list(limit)


def _job_of(agent: Any, job: str) -> Any:
    found = agent.jobs.get(job) if job else agent.current
    if found is None:
        raise RuntimeError(f"no job {job}" if job else "no job runs")
    return found


def show_cancel(job: dict[str, Any]) -> list[str]:
    return [f"job {job['name']} ({job['id']}) cancelled"]


@command("cancel", job=False, help="cancel a job: the one given, else the one under way", show=show_cancel)
def cancel(agent: Any, job: Annotated[str, "the job's id (default: the job under way)"] = "") -> dict[str, Any]:
    found = agent.cancel(_job_of(agent, job).id)
    return {"id": found.id, "name": found.name, "state": found.state}


def show_estop(result: Any) -> list[str]:
    return [f"emergency stop: {result}"]


@command("estop", job=False, help="every channel to zero, the job stopped", show=show_estop)
def estop(agent: Any) -> Any:
    if agent.current is not None:
        agent.current.cancel.set()
    return agent.estop("emergency stop asked for")


def show_continue(job: dict[str, Any]) -> list[str]:
    return [f"job {job['name']} ({job['id']}) continued"]


@command("continue", job=False, help="the person at the rig has done what the job waits for", show=show_continue)
def continue_(agent: Any, job: Annotated[str, "the waiting job's id"],
              text: Annotated[str, "what they would type at the rig"] = "") -> dict[str, Any]:
    found = agent.proceed(_job_of(agent, job).id, text)
    return {"id": found.id, "name": found.name, "state": found.state}
