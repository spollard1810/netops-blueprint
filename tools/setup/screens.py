"""The onboarding in the terminal. Draws the steps of steps.py and knows nothing about what they do."""

import asyncio

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.suggester import Suggester
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    LoadingIndicator,
    OptionList,
    Select,
    SelectionList,
    Static,
)
from textual.widgets.option_list import Option

from . import steps
from .services import web

GOODBYE = "Everything is set up. NetBox: {}"


class Names(Suggester):
    """Completes the name after the last comma."""

    def __init__(self, names):
        super().__init__(case_sensitive=True)
        self.names = names

    async def get_suggestion(self, value):
        before, comma, last = value.rpartition(",")
        typed = last.lstrip()
        if not typed:
            return None
        for name in self.names:
            if name.casefold().startswith(typed.casefold()):
                return before + comma + last[: len(last) - len(typed)] + name
        return None


class Onboarding(App):
    TITLE = "NetOps onboarding"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    #steps { width: 32; height: 1fr; border-right: solid $primary; }
    #body { padding: 1 2; }
    #title { text-style: bold; color: $accent; }
    #intro { margin: 1 0; }
    .field { height: auto; margin-bottom: 1; }
    .field > Label { width: 26; }
    .field > Vertical { width: 1fr; height: auto; }
    .help { color: $text-muted; width: 1fr; height: auto; }
    Input, Select { max-width: 70; }
    DataTable { height: auto; max-height: 16; margin: 1 0; }
    SelectionList { height: auto; max-height: 18; border: none; }
    #buttons { height: auto; margin: 1 0; }
    #buttons Button { margin-right: 2; }
    #status { height: auto; }
    .good { color: $success; }
    .bad { color: $error; }
    LoadingIndicator { height: 3; }
    /* Textual draws a dark X in an empty box, which reads as ticked. */
    Checkbox > .toggle--button { color: $panel; background: $panel; }
    Checkbox.-on > .toggle--button { color: $text-success; }
    SelectionList > .selection-list--button { color: $panel; }
    SelectionList > .selection-list--button-highlighted { color: $panel; }
    """
    BINDINGS = [
        ("ctrl+s", "check", "Check and save"),
        ("ctrl+n", "next", "Next step"),
        ("ctrl+q", "quit", "Leave (progress is kept)"),
    ]

    def __init__(self):
        super().__init__()
        self.session = steps.Session(say=lambda text: self.call_from_thread(self.status, text))
        self.step = next((s for s in steps.STEPS if s.id not in self.session.done), steps.STEPS[-1])
        self.fields = []
        self.busy = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield OptionList(id="steps")
            yield VerticalScroll(id="body")
        yield Footer()

    def on_mount(self):
        self.show(self.step)

    # --- drawing -----------------------------------------------------------------------------------------------------

    def open(self, step):
        """Whether what this step was checked against is done."""
        return all(name in self.session.done for name in step.needs)

    def list_steps(self):
        menu = self.query_one("#steps", OptionList)
        menu.clear_options()
        for number, step in enumerate(steps.STEPS, 1):
            mark = "✓" if step.id in self.session.done else " "
            menu.add_option(
                Option(f"{mark} {number}. {step.title}", id=step.id, disabled=not self.open(step))
            )
        menu.highlighted = steps.STEPS.index(self.step)

    def show(self, step, values=None, result=None):
        """Draw a step: its form with `values`, and the result of the last check."""
        self.step, self.busy = step, True
        self.draw(step, values, result)

    @work(exclusive=True, group="show")
    async def draw(self, step, values, result):
        self.list_steps()
        body = self.query_one("#body")
        await body.remove_children()
        await body.mount(
            Static(step.title, id="title"),
            Static(step.intro, id="intro", markup=False),
            LoadingIndicator(),
        )
        reference, trouble = None, ""
        try:
            fields = await asyncio.to_thread(step.fields, self.session)
            reference = await asyncio.to_thread(step.reference, self.session)
        except Exception as error:  # the step says what is wrong; the screen stays usable
            fields, trouble = [], steps.problem_text(error)
        await body.query(LoadingIndicator).remove()
        kept = {} if isinstance(step, steps.Safety) else self.session.answers.get(step.id, {})
        values = values or {}
        form = [self.table(*reference)] if reference else []
        for field in fields:
            form.append(self.widget(field, values.get(field.name, kept.get(field.name, field.default))))
        buttons = [Button(step.action, id="check", variant="primary", disabled=bool(trouble))]
        if step.optional:
            buttons.append(Button("Skip", id="skip"))
        buttons.append(Button("Next", id="next", disabled=step.id not in self.session.done))
        await body.mount(
            *form, Horizontal(*buttons, id="buttons"), Static("", id="status", markup=False)
        )
        self.fields = fields
        self.conditions()
        if trouble:
            self.status(trouble, "bad")
        elif result:
            self.status(result.message, "good" if result.ok else "bad")
            if result.rows:
                await body.mount(self.table(result.columns, result.rows))
            self.call_after_refresh(body.scroll_end, animate=False)
        if result and result.ok:
            self.query_one("#next").focus(scroll_visible=False)
        elif inputs := [w for w in body.query("Input, Select, SelectionList") if w.display]:
            inputs[0].focus(
                scroll_visible=not result
            )  # after a refusal, too: what is typed then goes there
        self.busy = False

    @staticmethod
    def table(columns, rows):
        table = DataTable(cursor_type="row", zebra_stripes=True)
        table.add_columns(*columns)
        for row in rows:
            # Text: a plain string would turn :CD: in a fingerprint into an emoji and [x] in a name into markup.
            table.add_row(*(Text(str(cell)) for cell in row))
        return table

    def widget(self, field, value):
        name = f"field-{field.name}"
        label, help = field.label, field.help
        if field.kind == "confirm":
            label, box = "", Checkbox(Content(field.label), bool(value), id=name, compact=True)
        elif field.kind == "choice":
            options = [(text, key) for key, text in field.options]
            box = Select(options, value=value, allow_blank=False, compact=True, id=name)
        elif field.kind == "many":
            box = SelectionList(
                *((Content(text), key, key in value) for key, text in field.options), id=name
            )
        else:
            box = Input(
                str(value or ""),
                password=field.kind == "secret",
                suggester=Names(field.suggestions) if field.suggestions else None,
                compact=True,
                id=name,
            )
        below = [Label(help, classes="help", markup=False)] if help else []
        return Horizontal(Label(label, markup=False), Vertical(box, *below), classes="field")

    def values(self):
        found = {}
        for field in self.fields:
            box = self.query_one(f"#field-{field.name}")
            found[field.name] = box.selected if field.kind == "many" else box.value
        return found

    def conditions(self):
        """Hide what the chosen kind of login does not need."""
        values = self.values()
        for field in self.fields:
            if field.when:
                row = self.query_one(f"#field-{field.name}").parent.parent
                row.display = values[field.when[0]] == field.when[1]

    def status(self, text, kind=""):
        for box in self.query("#status").results(Static):
            box.update(text)
            box.set_classes(kind)

    # --- acting ------------------------------------------------------------------------------------------------------

    @on(Select.Changed)
    @on(Input.Changed, "#field-folder")
    def changed(self):
        if not self.busy:
            self.conditions()

    @on(OptionList.OptionSelected, "#steps")
    def chosen(self, event):
        if not self.busy:
            self.show(steps.STEPS[event.option_index])

    @on(Input.Submitted)
    @on(Button.Pressed, "#check")
    def action_check(self):
        if (
            not self.busy
            and self.query("#check").results(Button)
            and not self.query_one("#check").disabled
        ):
            self.check()

    @on(Button.Pressed, "#skip")
    def skip(self):
        self.session.finish(self.step, {}, [])
        self.action_next()

    @on(Button.Pressed, "#next")
    def action_next(self):
        if self.busy or self.step.id not in self.session.done:
            return
        for step in steps.STEPS[steps.STEPS.index(self.step) + 1 :]:
            if self.open(step):
                self.show(step)
                return
        self.exit(message=GOODBYE.format(web("netbox")))

    @work(exclusive=True, group="check")
    async def check(self):
        step, values, fields = self.step, self.values(), self.fields
        self.busy = True
        for button in self.query(Button):
            button.disabled = True
        self.status("Checking...")
        try:
            result = await asyncio.to_thread(step.run, self.session, values)
        except Exception as error:  # shown, never a crash that loses what was typed
            result = steps.Result(steps.problem_text(error), ok=False)
        finally:
            self.busy = False
        if result.ok:
            self.session.finish(step, values, fields)
        self.show(step, values, result)
