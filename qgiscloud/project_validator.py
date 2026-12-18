# -*- coding: utf-8 -*-
"""Checks a QGIS project before it is published to QGIS Cloud.

Errors block publishing; warnings let the user publish anyway.
"""

from collections import Counter
from dataclasses import dataclass, field
from html import escape

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsLayerTree,
    QgsLayoutItemMap,
    QgsProject,
    QgsProjectServerValidator,
    QgsVectorLayer,
)

ERROR = "error"
WARNING = "warning"

# Characters that break layer names in QWC2
ILLEGAL_CHARS = set(",.;:+/'")

ServerError = QgsProjectServerValidator.ValidationError


@dataclass
class Issue:
    level: str
    title: str
    items: list = field(default_factory=list)
    hint: str = ""

    def __post_init__(self):
        self.items = sorted(set(self.items), key=str.lower)


def wms_name(layer):
    return layer.serverProperties().shortName() or layer.name()


def walk_tree(node, path=""):
    """Yield (node, path of parent groups) for every group and layer below node."""
    for child in node.children():
        yield child, path
        if QgsLayerTree.isGroup(child):
            yield from walk_tree(child, f"{path} > {child.name()}" if path else child.name())


def describe_unnamed(node, path):
    kind = QCoreApplication.translate("ProjectValidator", "group") if QgsLayerTree.isGroup(node) else QCoreApplication.translate("ProjectValidator", "layer")
    where = QCoreApplication.translate("ProjectValidator", "in group '{}'").format(path) if path else QCoreApplication.translate("ProjectValidator", "at the top level")
    return f"{kind} {where}"


def repeated(names):
    return [name for name, count in Counter(names).items() if count > 1]


def check_crs(project, layers):
    issues = []
    authid = project.crs().authid()
    if not authid:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "The project has no valid CRS."),
                            hint=QCoreApplication.translate("ProjectValidator", "Set a CRS in Project > Properties > CRS.")))
    elif authid.startswith("USER"):
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "The project uses a user-defined CRS, which is not supported."),
                            hint=QCoreApplication.translate("ProjectValidator", "Choose a standard CRS in Project > Properties > CRS.")))
    user_crs = [layer.name() for layer in layers if layer.crs().authid().startswith("USER")]
    if user_crs:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "These layers use a user-defined CRS, which is not supported:"),
                            user_crs, QCoreApplication.translate("ProjectValidator", "Set a standard CRS in the layer properties.")))
    return issues


def check_names(project, layers, map_name):
    tree = list(walk_tree(project.layerTreeRoot()))
    tree_names = [node.name() for node, _ in tree if node.name().strip()]
    layer_names = [wms_name(layer) for layer in layers]
    issues = []

    unnamed = [describe_unnamed(node, path) for node, path in tree if not node.name().strip()]
    if unnamed:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "Some layers or groups have no name. The web map cannot be created:"),
                            unnamed, QCoreApplication.translate("ProjectValidator", "Give every layer and group a name in the Layers panel.")))

    illegal = [name for name in layer_names if ILLEGAL_CHARS & set(name)]
    if illegal:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "These layer names contain characters that are not allowed ( , . ; : + / ' ):"),
                            illegal, QCoreApplication.translate("ProjectValidator", "Rename the layers, or set a short name in Layer properties > QGIS Server.")))

    repeated_in_tree = repeated(tree_names)
    if repeated_in_tree:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "These layer and/or group names are used more than once:"),
                            repeated_in_tree, QCoreApplication.translate("ProjectValidator", "Give every layer and group a unique name.")))

    repeated_short_names = set(repeated(layer_names)) - set(repeated_in_tree)
    if repeated_short_names:
        issues.append(Issue(ERROR, QCoreApplication.translate("ProjectValidator", "These WMS layer names (short names) are not unique:"),
                            repeated_short_names,
                            QCoreApplication.translate("ProjectValidator", "Make the short names unique in Layer properties > QGIS Server > Short name.")))

    if map_name and map_name in tree_names + layer_names:  # empty while the project is unsaved
        issues.append(Issue(ERROR,
                            QCoreApplication.translate("ProjectValidator", "A layer or group has the same name as the map ('{}'). The web map cannot be created.").format(map_name),
                            hint=QCoreApplication.translate("ProjectValidator", "Rename the layer/group, or save the project under a different file name (the map name is the file name).")))
    return issues


def root_layer_name(project):
    short_name, _ = project.readEntry("WMSRootName", "/", "")
    return short_name or project.title() or project.baseName()


def layers_without_encoding(layers):
    return [layer.name() for layer in layers
            if isinstance(layer, QgsVectorLayer) and layer.dataProvider().encoding() == "System"]


def check_server_validator(project, layers, names_already_checked):
    """QGIS' own QGIS Server checks.

    ValidationResult.identifier is never read: accessing it from Python crashes QGIS 4,
    so the affected layers are worked out here.
    """
    valid, results = QgsProjectServerValidator.validate(project)
    if valid:
        return []
    issues = []
    for error in {result.error for result in results}:
        text = QgsProjectServerValidator.displayValidationError(error)
        if error == ServerError.DuplicatedNames:
            if not names_already_checked:
                issues.append(Issue(WARNING, text, hint=QCoreApplication.translate("ProjectValidator", "Check the names and short names of layers and groups.")))
        elif error == ServerError.ProjectRootNameConflict:
            root = root_layer_name(project)
            clashing = [node.name() for node, _ in walk_tree(project.layerTreeRoot()) if node.name() == root]
            issues.append(Issue(ERROR, text, clashing,
                                QCoreApplication.translate("ProjectValidator", "Rename the layer/group, or change the project short name/title in Project > Properties > QGIS Server.")))
        elif error == ServerError.LayerEncoding:
            issues.append(Issue(WARNING, text, layers_without_encoding(layers),
                                QCoreApplication.translate("ProjectValidator", "Set the encoding in Layer properties > Source > Data source encoding.")))
        elif error == ServerError.ProjectShortName:
            issues.append(Issue(WARNING, text, hint=QCoreApplication.translate("ProjectValidator", "Check the settings in Project > Properties > QGIS Server.")))
        # LayerShortName is ignored: spaces and umlauts in names work in QGIS Cloud
    return issues


def check_server_settings(project):
    use_layer_ids, _ = project.readBoolEntry("WMSUseLayerIDs", "/", False)
    if not use_layer_ids:
        return []
    return [Issue(WARNING, QCoreApplication.translate("ProjectValidator", "'Use layer ids as names' is enabled, which is not properly supported by the web map."),
                  hint=QCoreApplication.translate("ProjectValidator", "Disable it in Project > Properties > QGIS Server > WMS."))]


def check_layouts(project):
    without_map = [layout.name() for layout in project.layoutManager().printLayouts()
                   if not any(isinstance(item, QgsLayoutItemMap) for item in layout.items())]
    if not without_map:
        return []
    return [Issue(WARNING, QCoreApplication.translate("ProjectValidator", "These print layouts have no map item and will not be available for printing in the web map:"),
                  without_map, QCoreApplication.translate("ProjectValidator", "Add a map item to the layout, or delete layouts you do not need."))]


def check_background_reprojection(iface, project):
    rendered = iface.mapCanvas().mapSettings().layers()
    if not rendered:
        return []
    background = rendered[-1]
    if background.providerType() != "wms" or background.crs() == project.crs():
        return []
    return [Issue(WARNING,
                  QCoreApplication.translate("ProjectValidator", "The background layer '{}' has a different CRS than the map, so the web map will be slow.").format(background.name()),
                  hint=QCoreApplication.translate("ProjectValidator", "Set the map CRS to {} in Project > Properties > CRS.").format(background.crs().authid()))]


def validate_project(iface, map_name, layers):
    """Return all issues of the current project, errors first."""
    project = QgsProject.instance()
    name_issues = check_names(project, layers, map_name)
    issues = (check_crs(project, layers)
              + name_issues
              + check_server_validator(project, layers, names_already_checked=bool(name_issues))
              + check_server_settings(project)
              + check_layouts(project)
              + check_background_reprojection(iface, project))
    return sorted(issues, key=lambda issue: issue.level != ERROR)


def issues_to_html(issues, max_items=15):
    sections = []
    for level, heading, color in ((ERROR, QCoreApplication.translate("ProjectValidator", "Must be fixed before publishing"), "#dc3c3d"),
                                  (WARNING, QCoreApplication.translate("ProjectValidator", "Warnings"), "#b07800")):
        entries = [issue_to_html(issue, max_items) for issue in issues if issue.level == level]
        if entries:
            sections.append(f"<h3 style='color:{color};margin:8px 0 4px'>{heading}</h3>"
                            f"<ul style='margin-top:0'>{''.join(entries)}</ul>")
    return "".join(sections)


def issue_to_html(issue, max_items):
    items = ""
    if issue.items:
        items = "<br>" + ", ".join(f"<b>{escape(item)}</b>" for item in issue.items[:max_items])
        hidden = len(issue.items) - max_items
        if hidden > 0:
            items += QCoreApplication.translate("ProjectValidator", " and {} more").format(hidden)
    hint = f"<br><i>{escape(issue.hint)}</i>" if issue.hint else ""
    return f"<li style='margin-bottom:6px'>{escape(issue.title)}{items}{hint}</li>"
