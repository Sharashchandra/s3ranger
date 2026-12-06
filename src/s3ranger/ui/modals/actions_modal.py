"""Contextual Actions popup modal for S3Ranger."""

from dataclasses import dataclass

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Label, ListItem, ListView


@dataclass(frozen=True)
class ObjectAction:
    """Descriptor for a contextually valid object action."""

    action: str
    key: str
    key_display: str
    label: str
    description: str
    danger: bool = False


class ActionMenuItem(ListItem):
    """Selectable action row inside ActionsModal."""

    def __init__(self, object_action: ObjectAction) -> None:
        super().__init__()
        self.object_action = object_action

    def compose(self) -> ComposeResult:
        key_classes = "action-item-key danger" if self.object_action.danger else "action-item-key"
        label_classes = "action-item-label danger" if self.object_action.danger else "action-item-label"
        with Horizontal(classes="action-item-row"):
            yield Label(self.object_action.key_display, classes=key_classes, markup=False)
            yield Label(self.object_action.label, classes=label_classes, markup=False)
            yield Label(self.object_action.description, classes="action-item-desc", markup=False)


class ActionsModal(ModalScreen[str | None]):
    """Popup menu listing all contextually valid actions for the current selection."""

    BINDINGS = [
        Binding("escape", "cancel", "Close", priority=True),
    ]

    def __init__(self, title: str, actions: list[ObjectAction]) -> None:
        super().__init__()
        self.menu_title = title
        self.actions = list(actions)
        self._shortcut_map: dict[str, str] = {
            item.key: item.action for item in self.actions
        }

    def compose(self) -> ComposeResult:
        with Container(id="actions-dialog"):
            with Container(id="actions-header"):
                yield Label(
                    self.menu_title,
                    classes="dialog-title",
                    id="actions-title",
                    markup=False,
                )
                yield Label(
                    "Enter, click, or press shortcut · Esc to close",
                    classes="dialog-subtitle",
                )
            yield ListView(
                *[ActionMenuItem(item) for item in self.actions],
                id="actions-list",
            )

    def on_mount(self) -> None:
        list_view = self.query_one("#actions-list", ListView)
        if self.actions:
            list_view.index = 0
        list_view.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, ActionMenuItem):
            self.dismiss(event.item.object_action.action)

    def on_key(self, event: events.Key) -> None:
        if event.key == "a":
            event.stop()
            event.prevent_default()
            self.dismiss(None)
            return
        if event.key in self._shortcut_map:
            event.stop()
            event.prevent_default()
            self.dismiss(self._shortcut_map[event.key])

    def action_cancel(self) -> None:
        """Close the actions menu without running an action."""
        self.dismiss(None)
