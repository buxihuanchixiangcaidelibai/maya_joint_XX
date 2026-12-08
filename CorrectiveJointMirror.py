# -*- coding: utf-8 -*-
"""Mirror corrective joints or transfer multiplier settings to existing joints."""

import math
import re

import maya.api.OpenMaya as om
import maya.cmds as cmds

import QuaternionCorrectiveCreator as qcc
from CorrectiveKeyframeMirror import _replace_side
from CorrectiveMultiAxis import mirrored_slot, standalone_rest


REFLECTION = om.MMatrix((-1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
SIDE_TOKEN = re.compile(r"_([LR])(?=_|$)")
MIRROR_SOURCE = "qcMirrorSource"


def _long(node):
    return (cmds.ls(node, long=True) or [node])[0]


def _parent(node):
    return (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]


def _mirrored_name(node, source_side, target_side):
    name = node.rsplit("|", 1)[-1]
    namespace, separator, base = name.rpartition(":")
    return namespace + separator + _replace_side(base, source_side, target_side)


def _side(node):
    token = SIDE_TOKEN.search(node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]) if node else None
    return "_" + token.group(1) if token else None


def _other_side(node, source_side, target_side):
    name = _mirrored_name(node, source_side, target_side)
    if name == node.rsplit("|", 1)[-1]:
        return _long(node)
    matches = cmds.ls(name, long=True) or []
    mirrored_path = _replace_side(_long(node), source_side, target_side)
    if mirrored_path in matches:
        return mirrored_path
    if len(matches) == 1:
        return matches[0]
    raise RuntimeError("无法唯一确定 {} 的对侧：{}。".format(qcc._short(node), name))


def _world(node):
    return om.MMatrix(cmds.getAttr(node + ".worldMatrix[0]")) if node else om.MMatrix()


def _rotation_matrix(values, order=0):
    radians = [om.MAngle(value, om.MAngle.uiUnit()).asRadians() for value in values]
    return om.MEulerRotation(*radians, order).asMatrix()


def _neutral_world(node):
    """Remove evaluated Euler rotation while retaining the parent and authored axes."""
    world = _world(node)
    if not node or not cmds.objExists(node + ".rotate"):
        return world
    follow = (cmds.listConnections(node + ".qcFollowNode", source=True, destination=False) or []
              if cmds.objExists(node + ".qcFollowNode") else [])
    if follow:
        follow_node = follow[0]
        return world * _world(follow_node).inverse() * _neutral_world(follow_node)
    rotate = cmds.getAttr(node + ".rotate")[0]
    rotate_axis = _rotation_matrix(cmds.getAttr(node + ".rotateAxis")[0])
    if max(abs(value) for value in rotate) < 1e-8:
        return world
    local_rotation = _rotation_matrix(rotate, cmds.getAttr(node + ".rotateOrder"))
    # Removing R from S * rotateAxis * R * jointOrient * parent preserves scale.
    neutral = rotate_axis * local_rotation.inverse() * rotate_axis.inverse() * world
    values = list(neutral)
    values[12:16] = list(world)[12:16]
    return om.MMatrix(values)


def _axis(matrix, index):
    vector = [0.0, 0.0, 0.0]
    vector[index] = 1.0
    return (om.MVector(*vector) * matrix).normal()


def _mirrored_input(plug, source_side, target_side):
    node, attr = plug.rsplit(".", 1)
    other = _other_side(node, source_side, target_side)
    if qcc._same_node(node, other) or not qcc.DRIVER_CHANNEL_RE.match(attr):
        target = other + "." + attr
        if not cmds.objExists(target):
            raise RuntimeError("对侧缺少连接属性 {}。".format(target))
        return target, 1
    kind, axis = attr[:-1], attr[-1]
    vector = _axis(_neutral_world(node), "XYZ".index(axis)) * REFLECTION
    if kind == "rotate":
        vector *= -1.0  # Rotation axes are axial vectors under a reflection.
    target_frame = _neutral_world(other)
    projections = [vector * _axis(target_frame, index) for index in range(3)]
    index = max(range(3), key=lambda candidate: abs(projections[candidate]))
    return other + "." + kind + "XYZ"[index], -1 if kind != "scale" and projections[index] < 0 else 1


def _target_root(source_root, source, target):
    try:
        return qcc._corrective_root_for_source(target)
    except RuntimeError as error:
        if not str(error).startswith("找不到"):
            raise
    if not _parent(target):
        raise RuntimeError("对侧源关节 {} 需要父级。".format(qcc._short(target)))
    name = qcc._short(target)
    group = _parent(_parent(source_root))
    inverse = (cmds.objExists(source_root + ".qcQuaternionInverse") and
               cmds.getAttr(source_root + ".qcQuaternionInverse"))
    weight = target + ".quatCorrectiveWeight"
    if not cmds.objExists(weight):
        value = cmds.getAttr(source + ".quatCorrectiveWeight") if cmds.objExists(source + ".quatCorrectiveWeight") else .5
        weight = qcc._quaternion_weight_attr(target, value)
    buffer = cmds.createNode("transform", name=name + "_QC_Root_QuatBlend_GRP", parent=group) if group else cmds.createNode(
        "transform", name=name + "_QC_Root_QuatBlend_GRP")
    frame = _neutral_world(target)
    orientation = om.MTransformationMatrix(frame).rotation()
    change = om.MTransformationMatrix(orientation.asMatrix())
    change.setTranslation(om.MVector(*list(frame)[12:15]), om.MSpace.kTransform)
    cmds.xform(buffer, worldSpace=True, matrix=list(change.asMatrix()))
    root = _long(cmds.createNode("joint", name=name + "_QC_DRV_ROOT_JNT", parent=buffer))
    cmds.setAttr(root + ".rotateOrder", cmds.getAttr(target + ".rotateOrder"))
    cmds.setAttr(root + ".radius", cmds.getAttr(source_root + ".radius"))
    cmds.setAttr(root + ".segmentScaleCompensate", 0)
    qcc._set_boolean_marker(root, "isQuaternionCorrectiveRoot")
    qcc._record_corrective_root_source(root, target)
    cmds.pointConstraint(target, root, maintainOffset=False)
    cmds.scaleConstraint(target, root, maintainOffset=False)
    qcc._make_local_quaternion_network(target, root, _long(buffer), inverse, weight)
    qcc._make_skin_joint(root, target, name + "_QC_SKIN_ROOT_JNT")
    return root


def _rotation_rest(driver, gains):
    angles = [standalone_rest(driver, "rotate" + axis) for axis in "XYZ"]
    for gain, channel in gains:
        if channel.startswith("rotate"):
            sums = [node for node in qcc._owned_transform_drive_nodes(gain) if cmds.nodeType(node) == "plusMinusAverage"]
            if sums:
                angles["XYZ".index(channel[-1])] = om.MAngle(
                    cmds.getAttr(sums[0] + ".input1D[0]"), om.MAngle.kDegrees).asUnits(om.MAngle.uiUnit())
    return angles


def _shape_rest(driver, sum_node, parent_frame):
    orientation = _rotation_matrix(cmds.getAttr(driver + ".jointOrient")[0])
    local = om.MTransformationMatrix(orientation)
    local.setTranslation(om.MVector(*cmds.getAttr(sum_node + ".input3D[0]")[0]), om.MSpace.kTransform)
    return local.asMatrix() * parent_frame


def _collect_branches(driver):
    nodes, move_plugs = qcc._surface_driver_move_graph(driver)
    gains = []
    branches = {}
    for plug in move_plugs:
        owner, attribute = plug.rsplit(".", 1)
        if attribute.startswith((qcc.ADDITIONAL_MULTIPLIER_PREFIX, qcc.DIRECTION_MULTIPLIER_PREFIX)):
            continue
        _target, axis = qcc._connected_multiplier_info(owner, attribute)
        axis = axis or qcc._recorded_primary_move_axis(driver)
        gain, _angle = qcc._movement_branch_nodes(owner, attribute, driver, axis)
        if gain and axis:
            branches[gain] = (plug, "translate" + axis, "input2")
    for gain in cmds.listConnections(driver + ".message", source=False, destination=True, type="multiplyDivide") or []:
        if not cmds.objExists(gain + ".qcTransformTarget"):
            continue
        nodes.extend(qcc._owned_transform_drive_nodes(gain) + qcc._gain_extra_nodes(gain + ".input2X") + [gain])
        plugs = [plug for _side, plug in qcc._gain_multipliers(gain + ".input2X")
                 if not plug.rsplit(".", 1)[-1].startswith(qcc.DIRECTION_MULTIPLIER_PREFIX)]
        if not plugs:
            continue
        plug = plugs[0]
        channel = "".join(qcc.TRANSFORM_MULTIPLIER_RE.match(plug.rsplit(".", 1)[-1]).groups())
        gains.append((gain, channel))
        branches[gain] = (plug, channel, "input2X")
    for gain in branches:
        for drive in qcc._additional_drives(gain):
            nodes.extend(qcc._additional_nodes(drive))
    nodes = list(dict.fromkeys(nodes))
    known = set(nodes)
    for node in nodes:
        for upstream in cmds.listConnections(node, source=True, destination=False) or []:
            if upstream not in known and cmds.objExists(upstream + ".isQuaternionMirrorInputFlip"):
                nodes.append(upstream)
                known.add(upstream)
    return nodes, gains, branches


def _copy_multiplier(source, target):
    curve = qcc._multiplier_curve(source)
    owner, attr = source.rsplit(".", 1)
    node, name = target.rsplit(".", 1)
    defaults = cmds.attributeQuery(attr, node=owner, listDefault=True) or [0.0]
    value = cmds.getAttr(curve + ".qcFixedMultiplier") if curve else cmds.getAttr(source)
    minimum = cmds.attributeQuery(attr, node=owner, minimum=True) or [None]
    maximum = cmds.attributeQuery(attr, node=owner, maximum=True) or [None]
    qcc._ensure_attr(node, name, defaults[0], minimum[0], maximum[0])
    cmds.setAttr(target, value)
    return curve


def _gradient_input(curve):
    converter = (cmds.listConnections(curve + ".qcAngleConverter", source=True, destination=False) or [None])[0]
    driver = qcc._plug_source(converter + ".input") if converter else ""
    if not driver:
        raise RuntimeError("渐变曲线 {} 缺少驱动通道。".format(curve))
    return driver, cmds.getAttr(converter + ".conversionFactor")


def _copy_gradient(curve, plug, mirrored_driver, sign, conversion_factor):
    owner, attribute = plug.rsplit(".", 1)
    copy = cmds.duplicate(curve, name="{}_{}_AngleCurve".format(qcc._short(owner), attribute))[0]
    if sign < 0:
        cmds.scaleKey(copy, floatScale=-1.0, floatPivot=0.0)
        tangents = cmds.keyTangent(curve, query=True, outTangentType=True) or []
        reversed_step = {"step": "stepnext", "stepnext": "step"}
        for index, tangent in enumerate(tangents[:-1]):
            if tangent in reversed_step:
                key = len(tangents) - 2 - index
                cmds.keyTangent(copy, edit=True, index=(key, key), outTangentType=reversed_step[tangent])
        before, after = cmds.getAttr(curve + ".preInfinity"), cmds.getAttr(curve + ".postInfinity")
        cmds.setAttr(copy + ".preInfinity", after)
        cmds.setAttr(copy + ".postInfinity", before)
    created = cmds.createNode("unitConversion", name=copy + "_Degrees")
    qcc._connect(mirrored_driver, created + ".input")
    qcc._connect(created + ".output", copy + ".input")
    cmds.setAttr(created + ".conversionFactor", conversion_factor)
    qcc._connect(created + ".message", copy + ".qcAngleConverter")
    qcc._connect(copy + ".output", plug)


def _validate_graph_inputs(driver, nodes, branches, source_side, target_side):
    private_nodes = {_long(node) for node in [driver, *nodes]}
    multipliers = set()
    for gain, (_base, _output, socket) in branches.items():
        multipliers.update(qcc._normalized_scene_plug(plug)
                           for _side, plug in qcc._gain_multipliers(gain + "." + socket))
        multipliers.update(qcc._normalized_scene_plug(qcc._plug_source(added + ".input2"))
                           for added in qcc._additional_drives(gain))
    for plug in multipliers:
        if curve := qcc._multiplier_curve(plug):
            _mirrored_input(_gradient_input(curve)[0], source_side, target_side)
        elif qcc._plug_source(plug):
            raise RuntimeError("{} 使用外部动画或连接".format(qcc._short(plug)))
    for node in nodes:
        connections = cmds.listConnections(
            node, source=True, destination=False, connections=True, plugs=True) or []
        for local, plug in zip(connections[::2], connections[1::2]):
            if mirrored_slot(local, plug):
                continue
            normalized = qcc._normalized_scene_plug(plug)
            if normalized not in multipliers and normalized.rsplit(".", 1)[0] not in private_nodes:
                _mirrored_input(normalized, source_side, target_side)


def _copy_driver_graph(driver, opposite, other, source_side, target_side, nodes, branches):
    """Clone private calculation nodes and their artist-facing multiplier plugs."""
    attributes = {}
    curves = []
    node_map = {driver: opposite}
    for node in nodes:
        original = _long(node)
        name = _replace_side(qcc._short(node), source_side, target_side) + "_Mirror#"
        node_map[original] = _long(cmds.duplicate(node, name=name)[0])
    for gain, (original, output, socket) in branches.items():
        base_name = re.sub(r"[^a-zA-Z0-9_]", "_", qcc._short(opposite))
        pattern = ("qcManual_{}Move" + output[-1] + "Multiplier" if output.startswith("translate") else
                   "qcTransform_{}_" + output + "Multiplier")
        base_attr = pattern.format(base_name)
        serial = 1
        while cmds.objExists(other + "." + base_attr):
            base_attr = pattern.format("{}_{}".format(base_name, serial))
            serial += 1
        original_plug = qcc._normalized_scene_plug(original)
        mappings = [(plug, base_attr if qcc._normalized_scene_plug(plug) == original_plug else
                    qcc.DIRECTION_MULTIPLIER_PREFIX + base_attr)
                    for _side, plug in qcc._gain_multipliers(gain + "." + socket)]
        for added in qcc._additional_drives(gain):
            attr, channel, positive = qcc._additional_definition(added)
            target_input, sign = _mirrored_input(qcc._additional_input(added), source_side, target_side)
            target_channel = target_input.rsplit(".", 1)[-1]
            mirrored_positive = positive if sign > 0 else not positive
            clone = node_map[_long(added)]
            qcc._set_locked_string_attr(clone, "qcAdditionalChannel", target_channel)
            cmds.setAttr(clone + ".qcAdditionalPositive", mirrored_positive)
            attr_name = "{}{}_{}{}Multiplier".format(qcc.ADDITIONAL_MULTIPLIER_PREFIX, base_attr,
                                                      "Pos" if mirrored_positive else "Neg", target_channel[-1])
            mappings.append((qcc._plug_source(added + ".input2"), attr_name))
        for plug, attr_name in mappings:
            original_plug = qcc._normalized_scene_plug(plug)
            target = other + "." + attr_name
            serial = 1
            while cmds.objExists(target):
                target = other + "." + attr_name.removesuffix("Multiplier") + "_{}Multiplier".format(serial)
                serial += 1
            source_curve = _copy_multiplier(original_plug, target)
            attributes[original_plug] = target
            if source_curve:
                curves.append((source_curve, target))

    input_cache = {}

    def mapped_plug(plug):
        key = qcc._normalized_scene_plug(plug)
        if key in attributes:
            return attributes[key]
        node, attr = key.rsplit(".", 1)
        if node in node_map:
            return node_map[node] + "." + attr
        if key not in input_cache:
            mapped, sign = _mirrored_input(key, source_side, target_side)
            if sign < 0:
                converter = cmds.createNode("unitConversion", name=qcc._short(opposite) + "_MirrorInput#")
                qcc._set_boolean_marker(converter, "isQuaternionChannelInput")
                qcc._set_boolean_marker(converter, "isQuaternionMirrorInputFlip")
                qcc._connect(mapped, converter + ".input")
                cmds.setAttr(converter + ".conversionFactor", -1.0)
                mapped = converter + ".output"
            input_cache[key] = mapped
        return input_cache[key]

    for node in nodes:
        plugs = cmds.listConnections(node, source=True, destination=False, connections=True, plugs=True) or []
        for local, incoming in zip(plugs[::2], plugs[1::2]):
            slot = mirrored_slot(local, incoming)
            if slot:
                cmds.removeMultiInstance(mapped_plug(slot), b=True)
                continue
            qcc._connect(mapped_plug(incoming), mapped_plug(local))
    # Maya can infer a different conversion factor when the input type changes
    # from an angle plug to the scalar output of a mirror adapter.
    for node in nodes:
        if cmds.nodeType(node) == "unitConversion":
            cmds.setAttr(node_map[_long(node)] + ".conversionFactor", cmds.getAttr(node + ".conversionFactor"))
    for curve, plug in curves:
        input_plug, factor = _gradient_input(curve)
        mirrored_input, sign = _mirrored_input(input_plug, source_side, target_side)
        _copy_gradient(curve, plug, mirrored_input, sign, factor)
    return mapped_plug


def mirror_corrective(driver):
    driver = _long(driver)
    if qcc._driver_pose(driver):
        raise RuntimeError("请选择使用关节通道驱动的修型骨骼。")
    owner, driver_source, rotation_channel = qcc._transform_drive_source(driver)
    owner = _long(owner)
    source_side = _side(owner)
    if not source_side:
        raise RuntimeError("{} 的名称需要包含 _L 或 _R 才能确定对侧。".format(qcc._short(owner)))
    target_side = "_R" if source_side == "_L" else "_L"
    other = _other_side(owner, source_side, target_side)
    if cmds.nodeType(other) != "joint":
        raise RuntimeError("对侧对象 {} 需要是关节。".format(qcc._short(other)))
    parent = _parent(driver)
    source_root = qcc._corrective_root_from_selection(parent)
    nodes, gains, branches = _collect_branches(driver)
    sum_plug = qcc._plug_source(driver + ".translate")
    total = sum_plug.rsplit(".", 1)[0]
    move_axes = [channel[-1] for _plug, channel, _socket in branches.values() if channel.startswith("translate")]
    if not source_root or not total or sum_plug.rsplit(".", 1)[-1] != "output3D" or not move_axes:
        raise RuntimeError("{} 缺少完整的修型位移网络，请先恢复连接。".format(qcc._short(driver)))
    source_parent_frame = _neutral_world(parent)
    root = _target_root(source_root, owner, other)
    target_parent = root
    follow = (cmds.listConnections(parent + ".qcFollowNode", source=True, destination=False) or []
              if cmds.objExists(parent + ".qcFollowNode") else [])
    if follow:
        target_parent = qcc._manual_driver_parent_for_source(other, root, _other_side(follow[0], source_side, target_side))
    target_parent_frame = _neutral_world(target_parent)
    spatial_map = source_parent_frame * REFLECTION * target_parent_frame.inverse()
    local_matrix = (REFLECTION * _shape_rest(driver, total, source_parent_frame) * REFLECTION *
                    target_parent_frame.inverse())
    transform = om.MTransformationMatrix(local_matrix)
    name = _mirrored_name(driver, source_side, target_side)
    if name == driver.rsplit("|", 1)[-1]:
        name = qcc._short(other) + "_QC_DRV_JNT_Mirror"
    if cmds.objExists(name):
        name += "_Mirror#"
    opposite = _long(cmds.createNode("joint", name=name, parent=target_parent))
    cmds.setAttr(opposite + ".radius", cmds.getAttr(driver + ".radius"))
    cmds.setAttr(opposite + ".rotateOrder", cmds.getAttr(driver + ".rotateOrder"))
    cmds.setAttr(opposite + ".segmentScaleCompensate", 0)
    orientation = transform.rotation()
    cmds.setAttr(opposite + ".jointOrient", *[om.MAngle(value, om.MAngle.kRadians).asUnits(om.MAngle.uiUnit())
                                             for value in orientation], type="double3")
    for attr, values in (("rotateAxis", cmds.getAttr(driver + ".rotateAxis")[0]),
                         ("rotate", _rotation_rest(driver, gains))):
        cmds.setAttr(opposite + "." + attr, values[0], -values[1], -values[2], type="double3")
    rest = transform.translation(om.MSpace.kTransform)
    cmds.setAttr(opposite + ".translate", *rest, type="double3")
    cmds.setAttr(opposite + ".scale", *[standalone_rest(driver, "scale" + axis) for axis in "XYZ"],
                 type="double3")
    qcc._set_boolean_marker(opposite, "isQuaternionSurfaceDriver")
    qcc._set_boolean_marker(opposite, "isQuaternionMirroredCorrective")
    if cmds.objExists(driver + ".isQuaternionManualMoveTarget"):
        qcc._set_boolean_marker(opposite, "isQuaternionManualMoveTarget")
        qcc._record_manual_drive_version(opposite)

    source_skin = qcc._skin_joints_for_driver(driver)
    skin_parent = _other_side(_parent(source_skin[0]), source_side, target_side) if source_skin and _parent(source_skin[0]) else other
    _driver_name, skin_name = qcc._manual_corrective_names(opposite)
    skin = qcc._make_skin_joint(opposite, skin_parent, skin_name)
    qcc._record_driver_skin_pair(opposite, skin)
    primary_axis = qcc._recorded_primary_move_axis(driver) or move_axes[0]
    mapped_rotation, _sign = _mirrored_input(driver_source + "." + rotation_channel, source_side, target_side)
    qcc._record_axis_metadata(opposite, mapped_rotation[-1], primary_axis, move_axes)

    mapped_plug = _copy_driver_graph(driver, opposite, other, source_side, target_side, nodes, branches)
    new_sum = mapped_plug(total + ".output3D").rsplit(".", 1)[0]
    cmds.setAttr(new_sum + ".input3D[0]", *rest, type="double3")
    for index in cmds.getAttr(total + ".input3D", multiIndices=True) or []:
        if index == 0:
            continue
        vector = qcc._plug_source("{}.input3D[{}]".format(total, index)).rsplit(".", 1)[0]
        if vector and cmds.nodeType(vector) == "multiplyDivide":
            movement = om.MVector(*cmds.getAttr(vector + ".input1")[0]) * spatial_map
            cmds.setAttr(mapped_plug(vector + ".input1"), *movement, type="double3")
    qcc._connect(new_sum + ".output3D", opposite + ".translate")

    for _gain, channel in gains:
        output = qcc._plug_source(driver + "." + channel)
        new_output = mapped_plug(output)
        qcc._connect(new_output, opposite + "." + channel)
        if channel.startswith("rotate"):
            factor = cmds.getAttr(output.rsplit(".", 1)[0] + ".conversionFactor")
            converter = new_output.rsplit(".", 1)[0]
            cmds.setAttr(converter + ".conversionFactor", -factor if channel[-1] in "YZ" else factor)

    for gain, (_plug, channel, _socket) in branches.items():
        if channel.startswith("translate"):
            input_plug = qcc._upstream_transform_channel(gain)
            if input_plug:
                mapped, _sign = _mirrored_input(input_plug, source_side, target_side)
                node, input_channel = mapped.rsplit(".", 1)
                qcc._record_branch_input(opposite, channel[-1], node, input_channel)
    cmds.addAttr(opposite, longName=MIRROR_SOURCE, attributeType="message")
    qcc._connect(driver + ".message", opposite + "." + MIRROR_SOURCE)
    return opposite, skin, other


def _corrective_owner(driver):
    root = qcc._corrective_root_from_selection(_parent(driver))
    owner = qcc._recorded_corrective_root_source(root) if root else None
    if not owner:
        owner, _source, _channel = qcc._transform_drive_source(driver)
    return _long(owner)


def _current_driver_name(name):
    return re.sub(r"_QC_((?:Pos|Neg)[XYZ])_DRV_JNT", r"_QC_DRV_JNT_\1", name)


def _driver_identity(name):
    # The extra move axes can change independently on either side.
    return re.sub(r"(_QC_DRV_JNT_(?:Pos|Neg)[XYZ])(?:_[XYZ])+(\d*)$", r"\1\2", name)


def _find_counterpart(driver, candidates, source_side, target_side):
    """Prefer an authored link, then match the name within the opposite rig."""
    source_attr = driver + "." + MIRROR_SOURCE
    linked = (cmds.listConnections(source_attr, source=True, destination=False) or []
              if cmds.objExists(source_attr) else [])
    connections = cmds.listConnections(driver + ".message", source=False, destination=True, plugs=True) or []
    linked.extend(plug.rsplit(".", 1)[0] for plug in connections if plug.endswith("." + MIRROR_SOURCE))
    matches = set(candidates).intersection(_long(node) for node in linked)
    if not matches:
        name = _current_driver_name(_mirrored_name(driver, source_side, target_side))
        names = {node: _current_driver_name(node.rsplit("|", 1)[-1]) for node in candidates}
        matches = {node for node, candidate in names.items() if candidate == name}
        if not matches:
            identity = _driver_identity(name)
            matches = {node for node, candidate in names.items() if _driver_identity(candidate) == identity}
    if len(matches) > 1:
        raise RuntimeError("{} 对应到多根对侧修型骨骼。".format(qcc._short(driver)))
    return next(iter(matches), None)


def _missing_output(driver, opposite, gain, output):
    """Resolve a safe attachment point for a missing drive on an existing joint."""
    if not output.startswith("translate"):
        destination = opposite + "." + output
        if not qcc._plug_source(destination) and cmds.getAttr(destination, settable=True):
            terminal = qcc._plug_source(driver + "." + output)
            if terminal:
                return terminal, destination
        return None

    source_sum = qcc._plug_source(driver + ".translate")
    target_sum = qcc._plug_source(opposite + ".translate")
    if not (source_sum.endswith(".output3D") and target_sum.endswith(".output3D")):
        return None
    source_node = source_sum.rsplit(".", 1)[0]
    target_node = target_sum.rsplit(".", 1)[0]
    if (cmds.nodeType(target_node) != "plusMinusAverage" or
            cmds.getAttr(target_node + ".operation") != 1):
        return None
    vectors = cmds.listConnections(qcc._movement_offset_output(gain), source=False,
                                   destination=True, type="multiplyDivide", skipConversionNodes=True) or []
    for vector in vectors:
        connections = cmds.listConnections(vector + ".output", source=False, destination=True,
                                           plugs=True) or []
        if any(plug.startswith(source_node + ".input3D[") for plug in connections):
            slots = cmds.getAttr(target_node + ".input3D", multiIndices=True) or []
            return vector + ".output", "{}.input3D[{}]".format(target_node, max(slots, default=0) + 1)
    return None


def _output_chain(terminal, nodes):
    """Keep only the private dependencies that feed this output."""
    allowed = {_long(node) for node in nodes}
    remaining = [_long(terminal.rsplit(".", 1)[0])]
    result = {}
    while remaining:
        node = remaining.pop()
        if node in result or node not in allowed:
            continue
        result[node] = None
        remaining.extend(_long(upstream) for upstream in
                         (cmds.listConnections(node, source=True, destination=False) or []))
    return list(result)


def _copy_missing_output(driver, opposite, owner, gain, branch, chain, endpoints, source_side, target_side):
    _base, output, socket = branch
    terminal, destination = endpoints
    mapped_plug = _copy_driver_graph(
        driver, opposite, owner, source_side, target_side, chain, {gain: branch})
    result = mapped_plug(terminal)
    if output.startswith("translate"):
        vector = terminal.rsplit(".", 1)[0]
        spatial_map = _neutral_world(_parent(driver)) * REFLECTION * _neutral_world(_parent(opposite)).inverse()
        movement = om.MVector(*cmds.getAttr(vector + ".input1")[0]) * spatial_map
        cmds.setAttr(mapped_plug(vector + ".input1"), *movement, type="double3")
        axis = output[-1]
        axes = qcc._surface_driver_existing_move_axes(opposite)
        primary = qcc._recorded_primary_move_axis(opposite) or next(iter(axes), axis)
        qcc._record_axis_metadata(opposite, qcc._recorded_rotation_axis(opposite), primary, (*axes, axis))
        new_gain = mapped_plug(gain + ".input1").rsplit(".", 1)[0]
        actual_input = qcc._additional_input(new_gain)
        if actual_input:
            qcc._record_branch_input(opposite, axis, *actual_input.rsplit(".", 1))
    else:
        total = next(node for node in qcc._owned_transform_drive_nodes(gain)
                     if cmds.nodeType(node) == "plusMinusAverage")
        rest = cmds.getAttr(destination)
        if output.startswith("rotate"):
            converter = result.rsplit(".", 1)[0]
            factor = cmds.getAttr(terminal.rsplit(".", 1)[0] + ".conversionFactor")
            factor *= -1.0 if output[-1] in "YZ" else 1.0
            cmds.setAttr(converter + ".conversionFactor", factor)
            rest = om.MAngle(rest, om.MAngle.uiUnit()).asRadians() / factor
        else:
            limits = sorted((rest * 0.001, rest * 1000.0))
            clamp = result.rsplit(".", 1)[0]
            cmds.setAttr(clamp + ".minR", limits[0])
            cmds.setAttr(clamp + ".maxR", limits[1])
        cmds.setAttr(mapped_plug(total + ".input1D[0]"), rest)
    qcc._connect(result, destination)
    return len(qcc._gain_multipliers(gain + "." + socket)) + len(qcc._additional_drives(gain))


def _multiplier_branches(branches, mirror_to=None, skipped=None):
    """Index numeric plugs by output, and distinguish supplementary inputs."""
    result = {}
    for gain, (base, output, socket) in branches.items():
        input_socket = ".input1" if socket == "input2" else ".input1X"
        input_node = qcc._plug_source(gain + input_socket).rsplit(".", 1)[0]
        input_plug = qcc._upstream_transform_channel(input_node)
        actual_input = qcc._normalized_scene_plug(input_plug)
        selector = qcc._plug_source(gain + "." + socket).rsplit(".", 1)[0]
        if selector and qcc._direction_selector(selector):
            # A mirror adapter can reverse which raw rotation reaches each slot.
            sign = 1
            signed = qcc._plug_source(selector + ".firstTerm").rsplit(".", 1)[0]
            while signed and cmds.nodeType(signed) == "unitConversion":
                if cmds.objExists(signed + ".isQuaternionMirrorInputFlip"):
                    sign *= -1
                signed = qcc._plug_source(signed + ".input").rsplit(".", 1)[0]
            if mirror_to and actual_input:
                try:
                    _mapped, mirror_sign = _mirrored_input(actual_input, *mirror_to)
                except RuntimeError as error:
                    skipped.append(str(error))
                    continue
                sign *= mirror_sign
            for direction, plug in qcc._gain_multipliers(gain + "." + socket):
                key = (output, "split", direction * sign)
                result.setdefault(key, []).append((qcc._normalized_scene_plug(plug), actual_input, gain, None))
        else:
            positive = qcc._single_bend_direction(input_node) if input_node and socket == "input2" else None
            key = (output, "base")
            if positive is not None and cmds.objExists(gain + ".isQuaternionIndependentDirectionDrive"):
                try:
                    match_input, sign = _mirrored_input(actual_input, *mirror_to) if mirror_to else (actual_input, 1)
                except RuntimeError as error:
                    skipped.append(str(error))
                    continue
                key = (output, "direction", qcc._normalized_scene_plug(match_input), positive == (sign > 0))
            result.setdefault(key, []).append((qcc._normalized_scene_plug(base), actual_input, gain, positive))

        for added in qcc._additional_drives(gain):
            input_plug = qcc._additional_input(added)
            if not input_plug:
                continue
            _attribute, _channel, positive = qcc._additional_definition(added)
            try:
                match_input, sign = _mirrored_input(input_plug, *mirror_to) if mirror_to else (input_plug, 1)
            except RuntimeError as error:
                skipped.append(str(error))
                continue
            key = (output, "direction", qcc._normalized_scene_plug(match_input), positive == (sign > 0))
            plug = qcc._normalized_scene_plug(qcc._plug_source(added + ".input2"))
            result.setdefault(key, []).append((plug, qcc._normalized_scene_plug(input_plug), added, positive))
    return result


def _gain_update(source, target, target_input, source_side, target_side):
    source_curve = qcc._multiplier_curve(source)
    target_curve = qcc._multiplier_curve(target)
    if cmds.getAttr(target, lock=True):
        raise RuntimeError("{} 已锁定".format(qcc._short(target)))
    if (not source_curve and qcc._plug_source(source)) or (not target_curve and qcc._plug_source(target)):
        raise RuntimeError("{} 使用外部动画或连接".format(qcc._short(target)))
    if len(qcc._multiplier_destinations(target)) != 1:
        raise RuntimeError("{} 由多个驱动共用".format(qcc._short(target)))
    if target_curve:
        outputs = cmds.listConnections(target_curve + ".output", source=False, destination=True, plugs=True) or []
        if {qcc._normalized_scene_plug(plug) for plug in outputs} != {target}:
            raise RuntimeError("{} 的渐变曲线由多个倍率共用".format(qcc._short(target)))
    if source_curve:
        driver, factor = _gradient_input(source_curve)
        mirrored, sign = _mirrored_input(driver, source_side, target_side)
        if qcc._normalized_scene_plug(mirrored) != target_input:
            raise RuntimeError("{} 的旋转输入与对侧曲线不对应".format(qcc._short(target)))
        return target, None, (source_curve, mirrored, sign, factor)
    value = cmds.getAttr(source)
    owner, attribute = target.rsplit(".", 1)
    minimum = cmds.attributeQuery(attribute, node=owner, minimum=True)
    maximum = cmds.attributeQuery(attribute, node=owner, maximum=True)
    if (minimum and value < minimum[0]) or (maximum and value > maximum[0]):
        raise RuntimeError("{} 超出对侧倍率的取值范围".format(qcc._short(target)))
    return target, value, None


def _plan_gain_updates(driver, opposite, source_branches, target_branches, source_side, target_side):
    updates, additions, skipped = [], [], []
    source = _multiplier_branches(source_branches, (source_side, target_side), skipped)
    target = _multiplier_branches(target_branches)
    used = set()
    if not source and not skipped:
        skipped.append("{} 没有可同步的倍率".format(qcc._short(driver)))
    for key in sorted(source, key=lambda key: key[1] == "direction"):
        output, kind, *_direction = key
        for source_plug, source_input, source_gain, positive in source[key]:
            candidates = [item for item in target.get(key, ()) if item[0] not in used]
            if not candidates and positive is not None:
                try:
                    if kind == "direction":
                        mapped_input, mapped_positive = key[2:]
                        alternatives = target.get((output, "base"), ())
                        matches = [item for item in alternatives
                                   if item[1] == mapped_input and item[3] == mapped_positive]
                    else:
                        mirror_input, sign = _mirrored_input(source_input, source_side, target_side)
                        mapped_input = qcc._normalized_scene_plug(mirror_input)
                        mapped_positive = positive == (sign > 0)
                        matches = target.get((output, "direction", mapped_input, mapped_positive), ())
                except RuntimeError as error:
                    skipped.append(str(error))
                    continue
                candidates = [item for item in matches if item[0] not in used]
                bases = [branch[0] for branch in target_branches.values() if branch[1] == output]
                if not candidates and not matches and len(bases) == 1 and len(source[key]) == 1:
                    additions.append((source_plug, source_gain, bases[0], output, mapped_input, mapped_positive))
                    continue
            if len(candidates) > 1 and source_input:
                try:
                    mirrored, _sign = _mirrored_input(source_input, source_side, target_side)
                except RuntimeError as error:
                    skipped.append(str(error))
                    continue
                candidates = [item for item in candidates if item[1] == qcc._normalized_scene_plug(mirrored)]
            if len(candidates) != 1:
                skipped.append("{} 的 {} 找不到对应的倍率（{}）".format(
                    qcc._short(opposite), output, qcc._short(source_plug)))
                continue
            plug, target_input, _gain, _sign = candidates[0]
            used.add(plug)
            try:
                updates.append(_gain_update(source_plug, plug, target_input, source_side, target_side))
            except (RuntimeError, ValueError) as error:
                skipped.append(str(error))
    return updates, additions, skipped


def _apply_gain_update(target, value, gradient):
    qcc._delete_multiplier_curve(target, restore=False)
    if gradient:
        curve, mirrored, sign, factor = gradient
        _copy_gradient(curve, target, mirrored, sign, factor)
    else:
        cmds.setAttr(target, value)


def _sync_gain_settings(driver, opposite, owner, source_side, target_side):
    nodes, _gains, source = _collect_branches(driver)
    _nodes, _gains, target = _collect_branches(opposite)
    target_outputs = {output for _plug, output, _socket in target.values()}
    copied_outputs, skipped = set(), []
    count = 0
    for gain, branch in source.items():
        output = branch[1]
        if output in target_outputs or output in copied_outputs:
            continue
        copied_outputs.add(output)
        endpoints = _missing_output(driver, opposite, gain, output)
        if not endpoints:
            skipped.append("{} 的 {} 已有其他连接或缺少可用的驱动求和节点。".format(qcc._short(opposite), output))
            continue
        chain = _output_chain(endpoints[0], nodes)
        if _long(gain) not in chain:
            skipped.append("{} 的 {} 缺少完整的驱动网络。".format(qcc._short(driver), output))
            continue
        try:
            _validate_graph_inputs(driver, chain, {gain: branch}, source_side, target_side)
        except RuntimeError as error:
            skipped.append("{} 的 {} 无法镜像（{}）".format(qcc._short(driver), output, error))
            continue
        count += _copy_missing_output(
            driver, opposite, owner, gain, branch, chain, endpoints, source_side, target_side)

    remaining = {gain: branch for gain, branch in source.items() if branch[1] not in copied_outputs}
    if not remaining:
        return count, skipped or ([] if source else ["{} 没有可同步的倍率".format(qcc._short(driver))])
    updates, additions, issues = _plan_gain_updates(
        driver, opposite, remaining, target, source_side, target_side)
    for update in updates:
        _apply_gain_update(*update)
    for source_plug, source_gain, target_base, output, input_plug, positive in additions:
        owner, base_attr = target_base.rsplit(".", 1)
        input_node, input_channel = input_plug.rsplit(".", 1)
        kind, axis = output[:-1], output[-1]
        curve = qcc._multiplier_curve(source_plug)
        if not curve and qcc._plug_source(source_plug):
            issues.append("{} 使用外部动画或连接".format(qcc._short(source_plug)))
            continue
        if curve:
            driver_input, factor = _gradient_input(curve)
            mirrored, sign = _mirrored_input(driver_input, source_side, target_side)
            if qcc._normalized_scene_plug(mirrored) != input_plug:
                issues.append("{} 的曲线输入与旋转驱动不对应".format(qcc._short(source_plug)))
                continue
        angle = qcc._plug_source(source_gain + ".input1").rsplit(".", 1)[0]
        _gain, attribute = qcc._add_direction_drive(
            owner, base_attr, opposite, axis, kind, input_node, input_channel, positive,
            base_distance=cmds.getAttr(angle + ".input2"))
        destination = owner + "." + attribute
        _copy_multiplier(source_plug, destination)
        if curve:
            _copy_gradient(curve, destination, mirrored, sign, factor)
        count += 1
    return count + len(updates), skipped + issues


def mirror_batch(source_side, selected=None, create_missing=False):
    """Sync one direction. `selected=None` uses all corrective joints in the scene."""
    if source_side not in ("_L", "_R"):
        raise ValueError("请选择有效的镜像方向。")
    target_side = "_R" if source_side == "_L" else "_L"
    selected = {_long(node) for node in selected} if selected is not None else None
    drivers = cmds.ls("*.isQuaternionSurfaceDriver", objectsOnly=True, long=True, recursive=True) or []
    owners, groups = {}, {}
    skipped = []
    for driver in dict.fromkeys(drivers):
        try:
            owner = _corrective_owner(driver)
        except (RuntimeError, ValueError) as error:
            if selected is not None and driver in selected:
                skipped.append(str(error))
            continue
        owners[driver] = owner
        groups.setdefault(owner, []).append(driver)

    by_target = {}
    missing = []
    for driver, owner in owners.items():
        if selected is not None and driver not in selected:
            continue
        if _side(owner) != source_side:
            if selected is not None:
                skipped.append("{} 不在源侧".format(qcc._short(driver)))
            continue
        try:
            if qcc._driver_pose(driver):
                raise RuntimeError("{} 使用姿势驱动".format(qcc._short(driver)))
            other_owner = _other_side(owner, source_side, target_side)
            if cmds.nodeType(other_owner) != "joint":
                raise RuntimeError("{} 的对侧对象需要是关节".format(qcc._short(owner)))
            opposite = _find_counterpart(driver, groups.get(other_owner, ()), source_side, target_side)
            if opposite:
                by_target.setdefault((opposite, other_owner), []).append(driver)
            elif create_missing:
                missing.append((driver, other_owner))
            else:
                skipped.append("{} 缺少对侧修型骨骼".format(qcc._short(driver)))
        except (RuntimeError, ValueError) as error:
            skipped.append(str(error))

    changed = []
    count = 0
    for (opposite, owner), sources in by_target.items():
        if len(sources) != 1 or qcc._driver_pose(opposite):
            skipped.append("{} 缺少唯一对应的关节通道驱动".format(qcc._short(opposite)))
            continue
        synchronized, issues = _sync_gain_settings(sources[0], opposite, owner, source_side, target_side)
        skipped.extend(issues)
        if synchronized:
            changed.append((opposite, owner))
            count += synchronized

    created = []
    for driver, owner in missing:
        opposite = _find_counterpart(driver, groups.get(owner, ()), source_side, target_side)
        if opposite:
            skipped.append("{} 的对侧名称已被另一根修型骨骼占用".format(qcc._short(driver)))
            continue
        opposite, _skin, _owner = mirror_corrective(driver)
        created.append((opposite, owner))
        groups.setdefault(owner, []).append(opposite)
        count += len(qcc._driver_multiplier_plugs(opposite))
    return created, changed, count, skipped
