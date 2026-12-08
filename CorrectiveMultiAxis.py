# -*- coding: utf-8 -*-
"""Pose-scoped corrective gains for existing Maya corrective joints."""

from contextlib import contextmanager
import math
import re

from maya import cmds
from PySide6 import QtCore, QtWidgets

import QuaternionCorrectiveCreator as qcc


CHUNK = "编辑多轴修型"
WEIGHT = "qcMultiAxisWeight"
ADJUSTMENT = "qcMultiAxisAdjustment"
ADAPTER = "qcMultiAxisAdapter"
_SLOT = re.compile(r"^(.+\.input[13]D\[\d+\])(?:\..+)?$")


def _incoming(plug):
    return cmds.listConnections(plug, source=True, destination=False) or []


def _link_owner(node, attribute, owner, index=None):
    if not cmds.objExists(node + "." + attribute):
        cmds.addAttr(node, longName=attribute, attributeType="message", multi=index is not None)
    destination = node + "." + attribute
    if index is not None:
        destination += "[{}]".format(index)
    cmds.connectAttr(owner + ".message", destination)


@contextmanager
def _edit():
    chunk = CHUNK
    if cmds.undoInfo(query=True, undoName=True) == chunk:
        chunk += "（再次）"
    cmds.undoInfo(openChunk=True, chunkName=chunk)
    try:
        yield
    except (RuntimeError, ValueError):
        cmds.undoInfo(closeChunk=True)
        if cmds.undoInfo(query=True, undoName=True) == chunk:
            cmds.undo()
        raise
    else:
        cmds.undoInfo(closeChunk=True)


def _wrapped(angle):
    return (angle + 180.0) % 360.0 - 180.0


def _source_angles(source):
    return tuple(qcc._rotation_degrees(source + ".rotate" + axis) for axis in "XYZ")


def poses():
    nodes = cmds.ls("*." + WEIGHT, objectsOnly=True, type="network", recursive=True) or []
    return [node for node in dict.fromkeys(nodes) if pose_source(node)]


def pose_source(pose):
    return next(iter(_incoming(pose + ".qcMultiAxisSource")), None)


def pose_label(pose):
    angles = cmds.getAttr(pose + ".qcMultiAxisCenter")[0]
    return "{} | {}".format(qcc._short(pose_source(pose)), "  ".join(
        "{} {:.1f}°".format(axis, angle) for axis, angle in zip("XYZ", angles)))


def _primary_axes(angles):
    return sorted(range(3), key=lambda index: abs(angles[index]), reverse=True)[:2]


def _pose_curves(pose):
    curves = []
    for index in range(3):
        linked = _incoming("{}.qcMultiAxisCurves[{}]".format(pose, index))
        if not linked:
            raise RuntimeError("这个姿势缺少旋转权重曲线，请重新记录。")
        curves.append(linked[0])
    return curves


def _curve_window(curve):
    return _curve_shape(curve)[0]


def _curve_shape(curve):
    angles = cmds.keyframe(curve, query=True, floatChange=True) or []
    weights = cmds.keyframe(curve, query=True, valueChange=True) or []
    if len(angles) not in (5, 6, 7) or len(weights) != len(angles):
        raise RuntimeError("这条过渡曲线的关键点结构已经改变。")
    peak = max(range(len(weights)), key=weights.__getitem__)
    if (peak not in (2, 3) or len(angles) - 1 - peak not in (2, 3)
            or not math.isclose(weights[peak], 1.0, abs_tol=1e-6)):
        raise RuntimeError("这条过渡曲线的峰值结构已经改变。")
    low, center, high = angles[1], angles[peak], angles[-2]
    left = ((center - angles[2]) / (center - low), weights[2]) if peak == 3 else None
    right = ((angles[-3] - center) / (high - center), weights[-3]) if len(angles) - peak == 4 else None
    return (low, center, high), (left, right)


def _shoulder_tangent(position, weight):
    # Limit the shared tangent so neither segment overshoots the neighboring key.
    return -min(6 * position * (1 - position),
                3 * (1 - weight) / position, 3 * weight / (1 - position))


def _falloff_value(distance, shoulder=None):
    u = min(1.0, max(0.0, distance))
    if shoulder is None:
        return 1 - u * u * (3 - 2 * u)
    position, weight = shoulder
    tangent = _shoulder_tangent(position, weight)
    if u <= position:
        t, start, end = u / position, 1.0, weight
        in_slope, out_slope = 0.0, tangent * position
    else:
        t, start, end = (u - position) / (1 - position), weight, 0.0
        in_slope, out_slope = tangent * (1 - position), 0.0
    blend = t * t * (3 - 2 * t)
    return (start * (1 - blend) + end * blend +
            t * (1 - t) * ((1 - t) * in_slope - t * out_slope))


def _remove_shoulders(curve, shoulders):
    if shoulders[1]:
        index = cmds.keyframe(curve, query=True, keyframeCount=True) - 3
        cmds.cutKey(curve, index=(index, index), clear=True)
    if shoulders[0]:
        cmds.cutKey(curve, index=(2, 2), clear=True)


def _add_shoulder(curve, side, center, width, shape):
    position, weight = shape
    sign = 1 if side else -1
    angle = center + sign * width * position
    cmds.setKeyframe(curve, float=angle, value=weight)
    index = 2 if not side else cmds.keyframe(curve, query=True, keyframeCount=True) - 3
    slope = sign * _shoulder_tangent(position, weight) / width
    # keyTangent angles use a frame-scaled slope even on unitless curves.
    frame = qcc.om.MTime(1, qcc.om.MTime.uiUnit()).asUnits(qcc.om.MTime.kSeconds)
    direction = qcc.om.MAngle(math.atan(slope * frame), qcc.om.MAngle.kRadians).asUnits(qcc.om.MAngle.uiUnit())
    cmds.keyTangent(curve, edit=True, index=(index, index), inTangentType="fixed", outTangentType="fixed",
                    inAngle=direction, outAngle=direction)


def _write_falloff(curve, center, left, right):
    if cmds.keyframe(curve, query=True, keyframeCount=True):
        _window, shoulders = _curve_shape(curve)
        _remove_shoulders(curve, shoulders)
        for index, angle in ((1, center - left), (3, center + right)):
            cmds.keyframe(curve, edit=True, absolute=True, index=(index, index), floatChange=angle)
            cmds.keyTangent(curve, edit=True, index=(index, index),
                            inTangentType="flat", outTangentType="flat")
        for side, (width, shape) in enumerate(zip((left, right), shoulders)):
            if shape is not None:
                _add_shoulder(curve, side, center, width, shape)
        return
    for offset, value in ((-180, 0), (-left, 0), (0, 1), (right, 0), (180, 0)):
        cmds.setKeyframe(curve, float=center + offset, value=value,
                         inTangentType="flat", outTangentType="flat")
    for attr in ("preInfinity", "postInfinity"):
        cmds.setAttr(curve + "." + attr, qcc.oma.MFnAnimCurve.kCycle)


def _falloff_limits(angles, index):
    if index not in _primary_axes(angles):
        return 150.0, 150.0
    center = angles[index]
    # Limit only the side facing the nearest neutral angle. Keep room to
    # extend independently on the other side.
    return min(150.0, center % 360.0), min(150.0, -center % 360.0)


def set_axis_falloff(pose, index, left, right):
    center = cmds.getAttr(pose + ".qcMultiAxisCenter")[0]
    max_left, max_right = _falloff_limits(center, index)
    _write_falloff(_pose_curves(pose)[index], center[index],
                   min(max_left, max(1.0, left)), min(max_right, max(1.0, right)))


def set_axis_shoulder(pose, index, side, position, weight):
    curve = _pose_curves(pose)[index]
    (low, center, high), shapes = _curve_shape(curve)
    if shapes[side] is not None:
        key = 2 if not side else cmds.keyframe(curve, query=True, keyframeCount=True) - 3
        cmds.cutKey(curve, index=(key, key), clear=True)
    width = high - center if side else center - low
    _add_shoulder(curve, side, center, width,
                  (min(.95, max(.05, position)), min(.98, max(.02, weight))))


def _set_radius(pose, radius):
    center = cmds.getAttr(pose + ".qcMultiAxisCenter")[0]
    primary = _primary_axes(center)
    for index, curve in enumerate(_pose_curves(pose)):
        width = min(radius, abs(center[index])) if index in primary else radius
        _write_falloff(curve, center[index], width, width)
    cmds.setAttr(pose + ".qcMultiAxisRadius", radius)


def capture(source, radius):
    source = cmds.ls(source, long=True)[0]
    qcc._validate_transform_drive_input(source, "rotateX")
    angles = tuple(_wrapped(angle) for angle in _source_angles(source))
    if sum(abs(angle) >= 1.0 for angle in angles) < 2:
        raise RuntimeError("请让旋转源至少有两个轴达到 1° 后再记录姿势。")
    for pose in poses():
        if not qcc._same_node(pose_source(pose), source):
            continue
        recorded = cmds.getAttr(pose + ".qcMultiAxisCenter")[0]
        if all(abs(_wrapped(a - b)) < .25 for a, b in zip(angles, recorded)):
            return pose

    prefix = qcc._short(source).rsplit(":", 1)[-1] + "_QC_MultiAxis"
    pose = cmds.createNode("network", name=prefix + "_Pose#", skipSelect=True)
    _link_owner(pose, "qcMultiAxisSource", source)
    cmds.addAttr(pose, longName="qcMultiAxisCenter", attributeType="double3")
    for axis in "XYZ":
        cmds.addAttr(pose, longName="qcMultiAxisCenter" + axis, attributeType="double",
                     parent="qcMultiAxisCenter")
    cmds.setAttr(pose + ".qcMultiAxisCenter", *angles, type="double3")
    cmds.addAttr(pose, longName="qcMultiAxisRadius", attributeType="double", minValue=1, maxValue=150)
    cmds.addAttr(pose, longName=WEIGHT, attributeType="double")

    curve_outputs = []
    for index, axis in enumerate("XYZ"):
        convert = cmds.createNode("unitConversion", name=prefix + "_Degrees" + axis + "#", skipSelect=True)
        curve = cmds.createNode("animCurveUU", name=prefix + "_Weight" + axis + "#", skipSelect=True)
        cmds.connectAttr(source + ".rotate" + axis, convert + ".input")
        cmds.setAttr(convert + ".conversionFactor", math.degrees(1))
        cmds.connectAttr(convert + ".output", curve + ".input")
        _link_owner(pose, "qcMultiAxisCurves", curve, index)
        _link_owner(pose, "qcMultiAxisNodes", curve, index * 2)
        _link_owner(pose, "qcMultiAxisNodes", convert, index * 2 + 1)
        curve_outputs.append(curve + ".output")
    result = curve_outputs[0]
    for index, output in enumerate(curve_outputs[1:], 6):
        node = cmds.createNode("multDoubleLinear", name=prefix + "_Weight#", skipSelect=True)
        cmds.connectAttr(result, node + ".input1")
        cmds.connectAttr(output, node + ".input2")
        _link_owner(pose, "qcMultiAxisNodes", node, index)
        result = node + ".output"
    cmds.connectAttr(result, pose + "." + WEIGHT)
    _set_radius(pose, radius)
    return pose


def _output_is_adjustment(plug):
    node = plug.rsplit(".", 1)[0]
    if cmds.objExists(node) and cmds.nodeType(node) == "unitConversion":
        node = qcc._plug_source(node + ".input").rsplit(".", 1)[0]
    return cmds.objExists(node + "." + ADJUSTMENT)


def mirrored_slot(plug, incoming):
    """Returns an array element that belongs to pose adjustments only."""
    match = _SLOT.fullmatch(plug) if _output_is_adjustment(incoming) else None
    return match.group(1) if match else None


def _adjustments(plug, connection):
    if not cmds.objExists(plug):
        return []
    nodes = cmds.listConnections(plug, type="multDoubleLinear", source=False, destination=True) or []
    return [node for node in dict.fromkeys(nodes) if cmds.objExists(node + "." + connection)]


def _pose_adjustments(pose):
    return _adjustments(pose + "." + WEIGHT, ADJUSTMENT)


def _target_adjustments(target):
    return _adjustments(target + ".message", "qcMultiAxisTarget")


def _target(node):
    return next(iter(_incoming(node + ".qcMultiAxisTarget")), None)


def _channel(node):
    return cmds.getAttr(node + ".qcMultiAxisChannel")


def _sum_node(plug, suffix):
    node, _, attr = plug.rpartition(".")
    if attr == suffix and cmds.nodeType(node) == "plusMinusAverage" and cmds.getAttr(node + ".operation") == 1:
        return node
    return None


def _standalone_sum(output, kind):
    """Provides a pose-only output for an otherwise free rotation or scale axis."""
    base = cmds.getAttr(output)
    if kind == "rotate":
        base = qcc._rotation_degrees(output)
    total = cmds.createNode("plusMinusAverage", name="QC_MultiAxisRest#", skipSelect=True)
    cmds.addAttr(total, longName=ADAPTER, attributeType="double", defaultValue=base)
    cmds.setAttr(total + ".input1D[0]", base)
    adapter = cmds.createNode("unitConversion" if kind == "rotate" else "clamp",
                              name="QC_MultiAxisOutput#", skipSelect=True)
    _link_owner(total, "qcMultiAxisAdapterResult", adapter)
    if kind == "rotate":
        cmds.connectAttr(total + ".output1D", adapter + ".input")
        cmds.connectAttr(adapter + ".output", output)
        cmds.setAttr(adapter + ".conversionFactor", math.radians(1))
    else:
        low, high = sorted((base * .001, base * 1000))
        cmds.setAttr(adapter + ".minR", low)
        cmds.setAttr(adapter + ".maxR", high)
        cmds.connectAttr(total + ".output1D", adapter + ".inputR")
        cmds.connectAttr(adapter + ".outputR", output)
    return total, adapter


def _transform_sum(source, kind):
    node = source.rpartition(".")[0]
    node_type, input_attr = ("unitConversion", ".input") if kind == "rotate" else ("clamp", ".inputR")
    total = (_sum_node(qcc._plug_source(node + input_attr), "output1D")
             if node and cmds.nodeType(node) == node_type else None)
    return total, node


def _scene_units(value, channel):
    if channel.startswith("rotate"):
        return qcc.om.MAngle(value, qcc.om.MAngle.kDegrees).asUnits(qcc.om.MAngle.uiUnit())
    return value


def standalone_rest(target, channel):
    destination = target + "." + channel
    total, _output = _transform_sum(qcc._plug_source(destination), channel[:-1])
    if total and cmds.objExists(total + "." + ADAPTER):
        return _scene_units(cmds.getAttr(total + "." + ADAPTER), channel)
    return cmds.getAttr(destination)


def _socket(target, channel):
    kind, axis = channel[:-1], channel[-1]
    if kind == "translate":
        total = _sum_node(qcc._plug_source(target + ".translate"), "output3D")
        if not total:
            raise RuntimeError("请先恢复 {} 的修型位移连接。".format(qcc._short(target)))
        index = max(cmds.getAttr(total + ".input3D", multiIndices=True) or [0]) + 1
        unit = qcc.om.MDistance(1, qcc.om.MDistance.uiUnit()).asCentimeters()
        return "{}.input3D[{}].input3D{}".format(total, index, axis.lower()), unit

    destination = target + "." + channel
    source = qcc._plug_source(destination)
    if not source and cmds.getAttr(destination, settable=True):
        if kind == "scale" and abs(cmds.getAttr(destination)) < 1e-8:
            raise RuntimeError("基础缩放为零，无法计算相对缩放。")
        total, output = _standalone_sum(destination, kind)
    else:
        total, output = _transform_sum(source, kind)
        owned = any(total in qcc._owned_transform_drive_nodes(gain)
                    for gain in (cmds.listConnections(target + ".message", source=False, destination=True,
                                                       type="multiplyDivide") or [])
                    if cmds.objExists(gain + ".qcTransformTarget"))
        if not total or not (owned or cmds.objExists(total + "." + ADAPTER)):
            raise RuntimeError("{} 的通道已锁定或由其他节点驱动。".format(destination))
    index = max(cmds.getAttr(total + ".input1D", multiIndices=True) or [0]) + 1
    if kind == "rotate":
        factor = cmds.getAttr(output + ".conversionFactor")
        if abs(factor) < 1e-8:
            raise RuntimeError("此旋转轴的输出转换系数为零。")
        unit = math.radians(9.0) / factor
    else:
        unit = cmds.getAttr(total + ".input1D[0]") * .1
    return "{}.input1D[{}]".format(total, index), unit


def add_adjustment(pose, target, channel):
    for node in _pose_adjustments(pose):
        if qcc._same_node(_target(node), target) and _channel(node) == channel:
            return node
    socket, unit = _socket(target, channel)
    node = cmds.createNode("multDoubleLinear", name="QC_MultiAxis_" + channel + "#", skipSelect=True)
    _link_owner(node, "qcMultiAxisTarget", target)
    qcc._set_locked_string_attr(node, "qcMultiAxisChannel", channel)
    qcc._set_boolean_marker(node, ADJUSTMENT)
    cmds.addAttr(node, longName="qcMultiplier", attributeType="double", minValue=-10, maxValue=10,
                 defaultValue=0, keyable=True)
    signal = cmds.createNode("multDoubleLinear", name="QC_MultiAxisUnit#", skipSelect=True)
    _link_owner(node, "qcMultiAxisUnit", signal)
    cmds.connectAttr(node + ".qcMultiplier", signal + ".input1")
    cmds.setAttr(signal + ".input2", unit)
    cmds.connectAttr(signal + ".output", node + ".input1")
    cmds.connectAttr(pose + "." + WEIGHT, node + ".input2")
    cmds.connectAttr(node + ".output", socket)
    return node


def _disconnect_adjustment(node):
    outputs = cmds.listConnections(node + ".output", source=False, destination=True,
                                  plugs=True, skipConversionNodes=True) or []
    for output in outputs:
        slot = mirrored_slot(output, node + ".output")
        if slot:
            cmds.removeMultiInstance(slot, b=True)
            yield slot.split(".", 1)[0]


def remove_adjustment(node):
    target, channel = _target(node), _channel(node)
    totals = list(_disconnect_adjustment(node))
    # Maya prunes the upstream network when its only weight reader is deleted
    # while still connected. Disconnect it so empty pose records stay editable.
    weight = qcc._plug_source(node + ".input2")
    if weight:
        cmds.disconnectAttr(weight, node + ".input2")
    cmds.delete([node] + _incoming(node + ".qcMultiAxisUnit"))
    for total in totals:
        if not cmds.objExists(total + "." + ADAPTER):
            continue
        if len(cmds.getAttr(total + ".input1D", multiIndices=True) or []) > 1:
            continue
        base = cmds.getAttr(total + "." + ADAPTER)
        cmds.delete([total] + _incoming(total + ".qcMultiAxisAdapterResult"))
        if target and not qcc._plug_source(target + "." + channel):
            cmds.setAttr(target + "." + channel, _scene_units(base, channel))


def remove_target_adjustments(target):
    for node in _target_adjustments(target):
        remove_adjustment(node)


def remove_pose(pose):
    for node in _pose_adjustments(pose):
        remove_adjustment(node)
    cmds.delete([pose] + _incoming(pose + ".qcMultiAxisNodes"))


def detach_channel_adjustments(target, channel):
    """Leaves pose records intact while an ordinary transform link is removed."""
    nodes = [node for node in _target_adjustments(target) if _channel(node) == channel]
    for node in nodes:
        list(_disconnect_adjustment(node))
    return nodes


def reconnect_channel_adjustments(nodes, target, channel):
    for node in nodes:
        socket, unit = _socket(target, channel)
        signal = _incoming(node + ".qcMultiAxisUnit")[0]
        cmds.setAttr(signal + ".input2", unit)
        cmds.connectAttr(node + ".output", socket)


class _TransitionPlot(qcc._MultiplierCurvePlot):
    """Edit the width and upper shape on either side of the recorded angle."""

    widthCommitted = QtCore.Signal(int, float)
    shoulderCommitted = QtCore.Signal(int, float, float)
    limitReached = QtCore.Signal(bool)

    def __init__(self, parent):
        super().__init__(parent, ordinate="权重")
        self.setMouseTracking(True)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.ClickFocus)
        self.handle_radius = 6.0
        self.falloff = None
        self.gesture = None

    def set_falloff(self, bounds, window, limits, samples, marker, shoulders=(None, None)):
        self.gesture = None
        self.falloff = (bounds, window, limits, samples, marker, shoulders) if bounds else None
        points = self._control_points(window, shoulders) if window else []
        super().set_curve(bounds, points, samples, -1, marker=marker)
        self.limitReached.emit(False)

    @staticmethod
    def _control_points(window, shoulders):
        low, center, high = window
        points = [(low, 0.0), (high, 0.0)]
        for span, shape in zip((low - center, high - center), shoulders):
            position, weight = shape if shape else (.25, _falloff_value(.25))
            points.append((center + span * position, weight))
        return points

    def _hit(self, position):
        if not self.falloff:
            return None
        index, point = min(enumerate(self.points),
                           key=lambda item: (self._position(*item[1]) - position).manhattanLength())
        if (self._position(*point) - position).manhattanLength() <= 17:
            return index % 2, point, "boundary" if index < 2 else "shape"
        center = self.falloff[1][1]
        slope = [(angle, value) for angle, value in self.samples if value >= .025]
        point = min(slope, default=None,
                    key=lambda point: (self._position(*point) - position).manhattanLength())
        if point:
            mode = "shape" if point[1] >= .70 else "slope"
            threshold = 22 if mode == "shape" else 14
            if (self._position(*point) - position).manhattanLength() <= threshold:
                side = int(point[0] > center or
                           (point[0] == center and position.x() > self._position(*point).x()))
                return side, point, mode
        return None

    @staticmethod
    def _weight(angle, center, left, right, shoulders):
        distance = _wrapped(angle - center)
        shoulder = shoulders[int(distance >= 0)]
        width = right if distance >= 0 else left
        return _falloff_value(abs(distance) / width, shoulder)

    def mousePressEvent(self, event):
        hit = self._hit(event.position()) if event.button() == QtCore.Qt.MouseButton.LeftButton else None
        if hit is None:
            return QtWidgets.QWidget.mousePressEvent(self, event)
        side, point, mode = hit
        xmin, xmax, ymin, ymax = self.bounds
        area = self._area()
        self.gesture = (side, point, mode, event.position(),
                        (xmax - xmin) / area.width(), (ymax - ymin) / area.height())
        self.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
        event.accept()

    def _width_at(self, position):
        side, (angle, value), mode, start, sx, sy = self.gesture
        center = self.falloff[1][1]
        sign = 1 if side else -1
        delta = position - start
        distance = sign * (angle + delta.x() * sx - center)
        proposed = distance
        if mode == "slope":
            value = min(.985, max(0.0, value - delta.y() * sy))
            shoulder = self.falloff[5][side]
            lo, hi = 0.0, 1.0
            for _ in range(18):
                sample = (lo + hi) * .5
                if _falloff_value(sample, shoulder) > value:
                    lo = sample
                else:
                    hi = sample
            proposed = max(0.0, distance) / hi
        limit = self.falloff[2][side]
        return min(limit, max(1.0, proposed)), proposed > limit + .01

    def _shape_at(self, position):
        side, (angle, weight), _mode, start, sx, sy = self.gesture
        low, center, high = self.falloff[1]
        delta = position - start
        span = high - center if side else low - center
        fraction = (angle + delta.x() * sx - center) / span
        return min(.95, max(.05, fraction)), min(.98, max(.02, weight - delta.y() * sy))

    def _preview(self, side, width=None, shape=None):
        bounds, (low, center, high), _limits, _samples, marker, existing = self.falloff
        widths = [center - low, high - center]
        shoulders = list(existing)
        if shape is not None:
            shoulders[side] = shape
        else:
            widths[side] = width
        left, right = widths
        low, high = center - left, center + right
        xmin, xmax, ymin, ymax = bounds
        xmin, xmax = min(xmin, low - 6), max(xmax, high + 6)
        points = self._control_points((low, center, high), shoulders)
        angles = sorted({xmin + (xmax - xmin) * step / 160 for step in range(161)} |
                        {center} | {angle for angle, _value in points})
        samples = [(angle, self._weight(angle, center, left, right, shoulders)) for angle in angles]
        if marker:
            marker = marker[0], self._weight(marker[0], center, left, right, shoulders)
        super().set_curve((xmin, xmax, ymin, ymax), points, samples,
                          side + 2 if shape is not None else side, marker=marker)

    def mouseMoveEvent(self, event):
        if self.gesture is None:
            hit = self._hit(event.position())
            if hit:
                self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor if hit[2] == "boundary" else
                               QtCore.Qt.CursorShape.SizeAllCursor)
            else:
                self.unsetCursor()
            return
        side, _point, mode, _start, _sx, _sy = self.gesture
        if mode == "shape":
            self._preview(side, shape=self._shape_at(event.position()))
        else:
            width, limited = self._width_at(event.position())
            self._preview(side, width=width)
            self.limitReached.emit(limited)
        event.accept()

    def mouseReleaseEvent(self, event):
        if not self.gesture or event.button() != QtCore.Qt.MouseButton.LeftButton:
            return QtWidgets.QWidget.mouseReleaseEvent(self, event)
        side, _point, mode, start, _sx, _sy = self.gesture
        falloff = self.falloff
        if (event.position() - start).manhattanLength() < 2:
            self.set_falloff(*falloff)
            event.accept()
            return
        if mode == "shape":
            shape = self._shape_at(event.position())
            self.set_falloff(*falloff)
            self.shoulderCommitted.emit(side, *shape)
            event.accept()
            return
        width, _limited = self._width_at(event.position())
        low, center, high = falloff[1]
        original = high - center if side else center - low
        self.set_falloff(*falloff)
        if abs(width - original) >= .05:
            self.widthCommitted.emit(side, round(width, 1))
        event.accept()

    def keyPressEvent(self, event):
        if self.gesture and event.key() == QtCore.Qt.Key.Key_Escape:
            self.set_falloff(*self.falloff)
            event.accept()
            return
        super().keyPressEvent(event)


class _TransitionEditor(QtWidgets.QDialog):
    """Edits the falloff of one pose axis while showing all three weights."""

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.setWindowTitle("多轴过渡曲线")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.resize(580, 380)
        self.snapshot = None
        self.pose = None

        layout = QtWidgets.QVBoxLayout(self)
        self.description = QtWidgets.QLabel()
        layout.addWidget(self.description)

        tools = QtWidgets.QHBoxLayout()
        tools.addWidget(QtWidgets.QLabel("过渡旋转轴"))
        self.axis = page.window._combo(list("XYZ"))
        self.axis.currentIndexChanged.connect(self._draw)
        tools.addWidget(self.axis)
        tools.addStretch()
        tools.addWidget(page._button("读取当前角度", self.read_pose))
        layout.addLayout(tools)

        self.plot = _TransitionPlot(self)
        self.plot.setMinimumHeight(200)
        self.plot.widthCommitted.connect(self._commit_drag)
        self.plot.shoulderCommitted.connect(self._commit_shoulder)
        self.plot.limitReached.connect(self._show_drag_hint)
        layout.addWidget(self.plot, 1)
        self.drag_hint = QtWidgets.QLabel()
        self.drag_hint.setObjectName("hintLabel")
        self._show_drag_hint()
        layout.addWidget(self.drag_hint)

        ranges = QtWidgets.QHBoxLayout()
        self.sides = []
        for label in ("低角度侧", "高角度侧"):
            ranges.addWidget(QtWidgets.QLabel(label))
            field = QtWidgets.QDoubleSpinBox()
            field.setDecimals(1)
            field.setRange(1, 150)
            field.setSuffix("°")
            field.setToolTip("距记录角度的衰减范围")
            self.sides.append(field)
            ranges.addWidget(field)
        ranges.addStretch()
        self.apply = page._button("应用范围", self._apply_widths, primary=True)
        ranges.addWidget(self.apply)
        layout.addLayout(ranges)

        self.readout = QtWidgets.QLabel()
        self.readout.setWordWrap(True)
        layout.addWidget(self.readout)

    def select_pose(self, pose):
        if pose != self.pose:
            self.pose = pose
            self.read_pose()
        else:
            self._draw()

    def read_pose(self):
        source = pose_source(self.pose) if self.pose and cmds.objExists(self.pose) else None
        self.snapshot = _source_angles(source) if source else None
        self._draw()

    def _draw(self, *_):
        try:
            functions = self._curve_functions()
        except RuntimeError as error:
            self.description.setText(str(error))
            self.readout.clear()
            self.plot.set_falloff(None, None, None, [], None)
            self.plot.hide()
            self.apply.setEnabled(False)
            return

        pose = self.pose
        index = self.axis.currentIndex()
        centers = cmds.getAttr(pose + ".qcMultiAxisCenter")[0]
        (low, center, high), shoulders = _curve_shape(_pose_curves(pose)[index])
        limits = _falloff_limits(centers, index)
        for field, value, limit in zip(self.sides, (center - low, high - center), limits):
            field.setMaximum(limit)
            field.setValue(value)
            field.setToolTip(
                "这一侧最多 {:.1f}°，让主轴在回到 0° 时结束补偿。".format(limit)
                if limit < 150 else "距记录角度的衰减范围。")

        marker = None
        if self.snapshot is not None:
            weights = [function.evaluate(angle) for function, angle in zip(functions, self.snapshot)]
            current = center + _wrapped(self.snapshot[index] - center)
            marker = current, weights[index]
            angles = "   ".join("{} {:.1f}°".format(axis, angle)
                                for axis, angle in zip("XYZ", self.snapshot))
            factors = "   ".join("{} {:.2f}".format(axis, weight) for axis, weight in zip("XYZ", weights))
            self.readout.setText("当前角度  {}\n各轴权重  {}    总权重 {:.3f}".format(
                angles, factors, math.prod(weights)))
        else:
            self.readout.clear()
        self.description.setText(pose_label(pose))
        self.plot.show()
        self.apply.setEnabled(True)

        margin = max(12.0, (high - low) * .15)
        xmin = min(low, marker[0] if marker else center) - margin
        xmax = max(high, marker[0] if marker else center) + margin
        angles = sorted({xmin + (xmax - xmin) * step / 160 for step in range(161)} | {low, center, high})
        samples = [(angle, functions[index].evaluate(angle)) for angle in angles]
        self.plot.set_falloff((xmin, xmax, -.08, 1.10), (low, center, high), limits, samples, marker, shoulders)

    def _curve_functions(self):
        if not self.pose or not cmds.objExists(self.pose):
            raise RuntimeError("请先选一个多轴姿势。")
        if not pose_source(self.pose):
            raise RuntimeError("这个姿势的旋转来源已断开。")
        curves = _pose_curves(self.pose)
        for curve in curves:
            _curve_window(curve)
        return [qcc.oma.MFnAnimCurve(qcc.om.MSelectionList().add(curve).getDependNode(0))
                for curve in curves]

    def _apply_widths(self):
        left, right = (field.value() for field in self.sides)
        if self.page._mutate(lambda: set_axis_falloff(self.pose, self.axis.currentIndex(), left, right))[0]:
            self.read_pose()

    def _show_drag_hint(self, limited=False):
        self.drag_hint.setText("这一侧已到范围上限。" if limited else
                               "拖上段控制点调整形状。拖底部圆点调整范围。")

    def _commit_drag(self, side, width):
        index = self.axis.currentIndex()
        low, center, high = _curve_window(_pose_curves(self.pose)[index])
        widths = [center - low, high - center]
        widths[side] = width
        if self.page._mutate(lambda: set_axis_falloff(self.pose, index, *widths))[0]:
            self.read_pose()

    def _commit_shoulder(self, side, position, weight):
        if self.page._mutate(
                lambda: set_axis_shoulder(self.pose, self.axis.currentIndex(), side, position, weight))[0]:
            self.read_pose()


class Page(QtWidgets.QWidget):
    """The multi-axis page only lists gains belonging to its selected pose."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.transition_editor = None
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        form = QtWidgets.QFormLayout()
        source_row = QtWidgets.QHBoxLayout()
        self.source = QtWidgets.QLineEdit()
        self.source.setPlaceholderText("例如 FKHip_L")
        source_row.addWidget(self.source, 1)
        source_row.addWidget(self._button("读取选择", self._read_source))
        source_row.addWidget(self._button("记录当前姿势", self._capture, primary=True))
        form.addRow("旋转来源", source_row)

        pose_row = QtWidgets.QHBoxLayout()
        self.records = QtWidgets.QComboBox()
        self.records.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.records.currentIndexChanged.connect(self._load_rows)
        pose_row.addWidget(self.records, 1)
        self.delete_record = self._button("删除姿势", self._delete_pose)
        pose_row.addWidget(self.delete_record)
        form.addRow("姿势记录", pose_row)

        radius_row = QtWidgets.QHBoxLayout()
        self.radius = QtWidgets.QDoubleSpinBox()
        self.radius.setRange(1, 150)
        self.radius.setDecimals(1)
        self.radius.setSuffix("°")
        self.radius.setValue(40)
        self.radius.setToolTip("当前角度偏离记录姿势时逐步减弱补偿。两个主要旋转轴归零时补偿为 0。")
        radius_row.addWidget(self.radius)
        self.apply_radius = self._button("更新范围", self._save_radius)
        self.apply_radius.setToolTip("将三个轴重新设为统一范围。单独编辑某一侧请使用过渡曲线。")
        radius_row.addWidget(self.apply_radius)
        self.edit_transition = self._button("过渡曲线…", self._open_transition)
        radius_row.addWidget(self.edit_transition)
        radius_row.addStretch()
        form.addRow("过渡范围", radius_row)
        layout.addLayout(form)

        axes = QtWidgets.QHBoxLayout()
        self.output = window._combo_data([(name, key) for key, name in qcc.DRIVER_OUTPUTS.items()])
        self.axis = window._combo(list("XYZ"))
        axes.addWidget(self.output)
        axes.addWidget(self.axis)
        self.add_row = self._button("为所选修型骨骼添加倍率", self._add)
        axes.addWidget(self.add_row)
        axes.addStretch()
        layout.addLayout(axes)

        self.table = QtWidgets.QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["修型骨骼 / 输出", "姿势倍率", ""])
        header = self.table.header()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemDoubleClicked.connect(self._select_target)
        layout.addWidget(self.table, 1)

    def _button(self, text, action, primary=False):
        button = QtWidgets.QPushButton(text)
        if primary:
            button.setObjectName("primaryButton")
        button.clicked.connect(action)
        return button

    def refresh(self, selected=None):
        if selected is None:
            selected = self.records.currentData()
        with QtCore.QSignalBlocker(self.records):
            self.records.clear()
            active = poses()
            if not active:
                self.records.addItem("尚未记录姿势", None)
            for pose in active:
                self.records.addItem(pose_label(pose), pose)
            self.records.setCurrentIndex(max(0, self.records.findData(selected)))
        self._load_rows()

    def _load_rows(self, *_):
        self.table.clear()
        pose = self.records.currentData()
        active = pose and cmds.objExists(pose + "." + WEIGHT)
        for widget in (self.add_row, self.apply_radius, self.delete_record, self.edit_transition):
            widget.setEnabled(bool(active))
        if self.transition_editor:
            self.transition_editor.select_pose(pose)
        if not active:
            return
        self.radius.setValue(cmds.getAttr(pose + ".qcMultiAxisRadius"))
        for node in _pose_adjustments(pose):
            target = _target(node)
            if target:
                self._row(node, target)

    def _row(self, node, target):
        channel = _channel(node)
        row = QtWidgets.QTreeWidgetItem(
            ["{} · {} {}".format(qcc._short(target), qcc.DRIVER_OUTPUTS[channel[:-1]], channel[-1]), "", ""])
        row.setToolTip(0, target)
        row.setData(0, QtCore.Qt.ItemDataRole.UserRole, node)
        self.table.addTopLevelItem(row)
        plug = node + ".qcMultiplier"
        editor = QtWidgets.QWidget()
        controls = QtWidgets.QHBoxLayout(editor)
        controls.setContentsMargins(4, 2, 4, 2)
        slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        slider.setRange(-1000, 1000)
        slider.setMinimumWidth(90)
        spin = QtWidgets.QDoubleSpinBox()
        spin.setRange(-10, 10)
        spin.setDecimals(3)
        spin.setSingleStep(.05)
        spin.setKeyboardTracking(False)
        spin.setValue(cmds.getAttr(plug))
        slider.setValue(round(spin.value() * 100))
        spin.setToolTip({
            "translate": "完全匹配姿势时，倍率 1 沿选定轴移动 1 个场景单位。",
            "rotate": "完全匹配姿势时，倍率 1 沿选定轴额外旋转 9°。",
            "scale": "完全匹配姿势时，倍率 1 在该轴基础缩放上增加 10%。",
        }[channel[:-1]])
        def set_value(value):
            with QtCore.QSignalBlocker(slider):
                slider.setValue(round(value * 100))
            if slider.isSliderDown():
                try:
                    cmds.setAttr(plug, value)
                except RuntimeError as error:
                    self.window._show_status(str(error), "error")
            else:
                self._mutate(lambda: cmds.setAttr(plug, value))

        spin.valueChanged.connect(set_value)
        slider.valueChanged.connect(lambda value: spin.setValue(value / 100.0))
        slider.sliderPressed.connect(lambda: self.window._begin_slider_edit(CHUNK))
        slider.sliderReleased.connect(self.window._end_slider_edit)
        controls.addWidget(slider, 1)
        controls.addWidget(spin)
        self.table.setItemWidget(row, 1, editor)
        self.table.setItemWidget(row, 2, self._button("删除", lambda: self._delete_row(node)))

    def _select_target(self, row, _column):
        node = row.data(0, QtCore.Qt.ItemDataRole.UserRole)
        target = _target(node) if node and cmds.objExists(node) else None
        if target:
            cmds.select(target, replace=True)

    def _mutate(self, action):
        try:
            with _edit():
                return True, action()
        except (RuntimeError, ValueError) as error:
            self.window._show_status(str(error), "error")
            return False, None

    def _read_source(self):
        selected = cmds.ls(selection=True, long=True, type=["joint", "transform"]) or []
        if len(selected) != 1:
            self.window._show_status("请在 Maya 中只选择一个源关节或控制器。", "warning")
            return
        self.source.setText(selected[0])

    def _capture(self):
        def record():
            source = self.window._resolve_driver_source_text(self.source.text())
            return capture(source, self.radius.value())
        done, pose = self._mutate(record)
        if done:
            self.refresh(pose)
            self.window._show_status("已记录多轴姿势。可为所选修型骨骼添加倍率。", "success")

    def _save_radius(self):
        pose = self.records.currentData()
        if self._mutate(lambda: _set_radius(pose, self.radius.value()))[0]:
            if self.transition_editor:
                self.transition_editor.read_pose()
            self.window._show_status("已更新姿势的过渡范围。", "success")

    def _open_transition(self):
        if not self.transition_editor:
            self.transition_editor = _TransitionEditor(self)
            self.transition_editor.finished.connect(self._close_transition)
        editor = self.transition_editor
        editor.select_pose(self.records.currentData())
        editor.show()
        editor.raise_()
        editor.activateWindow()

    def _close_transition(self, *_):
        self.transition_editor = None

    def _add(self):
        pose = self.records.currentData()
        channel = self.output.currentData() + self.axis.currentText()

        def apply_to_selection():
            drivers, _ignored = self.window._selected_surface_drivers()
            for driver in drivers:
                add_adjustment(pose, driver, channel)
        if self._mutate(apply_to_selection)[0]:
            self._load_rows()
            self.window._show_status("已添加姿势倍率。默认数值为 0。", "success")

    def _delete_row(self, node):
        if self._mutate(lambda: remove_adjustment(node))[0]:
            self._load_rows()

    def _delete_pose(self):
        if self._mutate(lambda: remove_pose(self.records.currentData()))[0]:
            self.refresh()
