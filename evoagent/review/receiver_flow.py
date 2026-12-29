"""Bounded JS/TS evidence for concrete class receivers in a parsed snapshot."""

from collections import defaultdict
from typing import NamedTuple


class _Receiver(NamedTuple):
    name: bytes
    constructed: bool = False


def receiver_type(node):
    """Use one named type or constructor, never a union or a guessed factory result."""
    if node.type == "assignment_expression":
        return None
    value = node.child_by_field_name("value")
    if value and value.type == "new_expression":
        name = value.child_by_field_name("constructor")
        return _Receiver(name.text, constructed=True) if name.type == "identifier" else None
    annotation = node.child_by_field_name("type")
    if annotation and annotation.named_child_count == 1:
        name = annotation.named_children[0]
        if name.type == "type_identifier":
            return _Receiver(name.text)


def _field(node):
    if node.type == "member_expression" and node.child_by_field_name("object").type == "this":
        return node.child_by_field_name("property").text


class ReceiverIndex:
    """Resolve local and exported instances once all source modules are known."""

    def __init__(self):
        self.exports = defaultdict(list)
        self.types = {}
        self.instances = defaultdict(list)
        self.methods = defaultdict(list)
        self.fields = {}
        self.uses = defaultdict(dict)
        self.effects = []
        self.calls = []

    @staticmethod
    def owner(scope):
        if scope.type == "method_definition" and scope.parent.type == "class_body":
            cls = scope.parent.parent
            if (cls.type == "class_declaration" and cls.parent.type in {"program", "export_statement"}
                    and not any(c.type == "static" for c in scope.children)):
                return cls.child_by_field_name("name").text

    def declaration(self, path, node, exposed, default, names):
        if not node:
            return
        if node.type == "class_declaration":
            owner = node.child_by_field_name("name").text
            if exposed:
                names.append((owner, b"default" if default else owner))
            for item in node.child_by_field_name("body").named_children:
                key = item.child_by_field_name("name") or item.child_by_field_name("property")
                if not key or any(c.type in {"static", "get", "set"} for c in item.children):
                    continue
                if item.type == "method_definition":
                    self.methods[path, owner, key.text].append((path, item.start_point.row + 1))
                elif item.type in {"public_field_definition", "field_definition"}:
                    self.fields[path, owner, key.text] = receiver_type(item)
        elif default and node.type == "new_expression":
            name = node.child_by_field_name("constructor")
            if name.type == "identifier":
                names.append((b"default", b"default"))
                self.instances[path, b"default"].append((_Receiver(name.text, True), node.start_point.row + 1))
        elif node.type == "lexical_declaration" and node.children[0].type == "const":
            for item in node.named_children:
                name = item.child_by_field_name("name")
                if name and name.type == "identifier" and (owner := receiver_type(item)):
                    self.instances[path, name.text].append((owner, item.start_point.row + 1))
                    if exposed:
                        names.append((name.text, name.text))

    def effect(self, index, owner, header, site, item):
        """Join operations on the same instance field across methods, including cleanup."""
        index._link(site, header)
        self.effects.append((header, site))
        target = item.child_by_field_name("left") or item.child_by_field_name("function")
        if target.type != "member_expression":
            return
        if item.type == "call_expression" and not _field(target):
            target = target.child_by_field_name("object")
        if (field := _field(target)) and (site[0], owner, field) not in self.methods:
            args = item.child_by_field_name("arguments")
            nested = [(site[0], arg.start_point.row + 1) for arg in args.named_children
                      if arg.type == "call_expression"] if args else []
            self.uses[site[0], owner, field].setdefault(header, (site, *nested[:1]))

    def call(self, site, owner, receiver, method, imports, types, shadowed):
        path = site[0]
        if receiver.type == "this":
            if owner:
                self.calls.append((site, method, _Receiver(owner), None))
        elif receiver.type == "identifier":
            name = receiver.text
            if name in types:
                if types[name] and types[name].name not in shadowed:
                    self.calls.append((site, method, types[name], None))
            elif name in imports and name not in shadowed:
                target, line = imports[name]
                if target[1]:
                    self.calls.append((site, method, target, line))
        elif owner and (field := _field(receiver)):
            if cls := self.fields.get((path, owner, field)):
                self.calls.append((site, method, cls, None))

    def _export(self, key):
        names = self.exports.get(key, ())
        return names[0] if len(names) == 1 else None

    def link(self, index):
        for site, method, owner, imported in self.calls:
            path = site[0]
            instance = None
            if imported:
                path, name = owner
                matches = self.instances.get((path, self._export(owner)), ())
                if len(matches) != 1:
                    continue
                owner, line = matches[0]
                instance = path, line
            if ref := self.types[path].get(owner.name):
                target, only = ref
                if only and owner.constructed:
                    continue
                path, owner = target[0], self._export(target)
            else:
                owner = owner.name
            matches = self.methods.get((path, owner, method), ())
            if len(matches) == 1:
                index._prefer(site, matches[0])
                index._link(matches[0], site)
                if instance:
                    index._link(site, instance)
                    index._link(site, (site[0], imported))

        # Two methods operating on the same field give a useful pair to inspect.
        # Avoid branching through a field shared by many unrelated methods.
        for operations in self.uses.values():
            if len(operations) == 2:
                (left, a), (right, b) = operations.items()
                index._link(a[0], b[0], both=True)
                index._prefer(left, *a, right, *b)
                index._prefer(right, *b, left, *a)
        for header, site in self.effects:
            index._link(header, site)
