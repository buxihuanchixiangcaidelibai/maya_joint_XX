# -*- coding: utf-8 -*-
"""在 Maya 中给选中的修型驱动骨骼补接旋转和缩放。只依赖 Maya 自带模块。

先选驱动骨骼，再在 Maya Script Editor 的 Python 页运行这个文件。
也可导入后调用 run()。新倍率出现在骨骼修型工具的“驱动管理”中。
"""

from collections import deque
import math
import re

import maya.api.OpenMaya as om
import maya.cmds as cmds


_ROTATION = re.compile(r"rotate[XYZ]$")
_MOVE_MULTIPLIER = re.compile(
    r"^(?:qc(?:Pos|Neg)[XYZ]Move[XYZ]?Multiplier|qcManual_.+Move[XYZ]?Multiplier|"
    r"quatCorrectiveRotationMoveMultiplier)$")
_MOVE_NODES = {
    "plusMinusAverage", "multiplyDivide", "multDoubleLinear",
    "addDoubleLinear", "clamp", "condition", "unitConversion",
}


def _incoming(node, plugs=False):
    return cmds.listConnections(node, source=True, destination=False, plugs=plugs) or []


def _joint_root(driver):
    parents = cmds.listRelatives(driver, parent=True, fullPath=True) or []
    if parents:
        parent = parents[0]
        if cmds.objExists(parent + ".qcCorrectiveRoot"):
            roots = _incoming(parent + ".qcCorrectiveRoot")
            if roots:
                return roots[0]
        if cmds.objExists(parent + ".isQuaternionCorrectiveRoot"):
            return parent
    return None


def _rotation_input(driver):
    starts = _incoming(driver + ".translate", plugs=True)
    if not starts and cmds.objExists(driver + ".qcStoredTranslateSource"):
        saved = cmds.getAttr(driver + ".qcStoredTranslateSource")
        if saved and cmds.objExists(saved):
            starts = [saved]
    if starts:
        total = starts[0].split(".", 1)[0]
        if cmds.nodeType(total) == "plusMinusAverage":
            starts = _incoming(total + ".input3D[1]", plugs=True) or starts

    queue = deque(starts)
    seen = set()
    rotation_plug = owner = None
    while queue:
        plug = queue.popleft()
        node, attribute = plug.rsplit(".", 1)
        if _ROTATION.fullmatch(attribute):
            rotation_plug = rotation_plug or plug
        elif _MOVE_MULTIPLIER.fullmatch(attribute):
            owner = owner or node
        elif node not in seen and cmds.nodeType(node) in _MOVE_NODES:
            seen.add(node)
            queue.extend(_incoming(node, plugs=True))

    root = _joint_root(driver)
    if root and cmds.objExists(root + ".qcSourceJoint"):
        sources = _incoming(root + ".qcSourceJoint")
        owner = sources[0] if sources else owner
    if rotation_plug:
        return owner or rotation_plug.rsplit(".", 1)[0], rotation_plug
    if owner and cmds.objExists(driver + ".qcRotationAxis"):
        index = cmds.getAttr(driver + ".qcRotationAxis")
        if 0 <= index < 3:
            return owner, owner + ".rotate" + "XYZ"[index]
    raise RuntimeError("无法从原有位移驱动识别旋转源。")


def _add_axis(driver, owner, input_plug, output):
    plug = driver + "." + output
    if _incoming(plug) or not cmds.getAttr(plug, settable=True):
        return None
    rotation = output.startswith("rotate")
    rest = cmds.getAttr(plug)
    if rotation:
        rest = om.MAngle(rest, om.MAngle.uiUnit()).asDegrees()
    elif abs(rest) < 1e-8:
        return None

    name = re.sub(r"[^a-zA-Z0-9_]", "_", driver.rsplit("|", 1)[-1])
    attribute = "qcTransform_{}_{}Multiplier".format(name, output)
    index = 1
    while cmds.attributeQuery(attribute, node=owner, exists=True):
        attribute = "qcTransform_{}_{}_{}Multiplier".format(name, index, output)
        index += 1
    multiplier = owner + "." + attribute
    cmds.addAttr(owner, longName=attribute, attributeType="double", keyable=True,
                 defaultValue=0.0, minValue=-10.0, maxValue=10.0)
    nodes = []

    def make(node_type, role):
        node = cmds.createNode(
            node_type, name="{}_{}_{}".format(name, output, role), skipSelect=True)
        nodes.append(node)
        return node

    try:
        gain = make("multiplyDivide", "Gain")
        convert = make("unitConversion", "Input")
        cmds.connectAttr(input_plug, convert + ".input")
        cmds.setAttr(convert + ".conversionFactor",
                     math.degrees(0.1 if rotation else rest / 900.0))
        cmds.connectAttr(convert + ".output", gain + ".input1X")
        cmds.connectAttr(multiplier, gain + ".input2X")
        total = make("plusMinusAverage", "RestPlusOffset")
        cmds.setAttr(total + ".input1D[0]", rest)
        cmds.connectAttr(gain + ".outputX", total + ".input1D[1]")
        if rotation:
            result = make("unitConversion", "Output")
            cmds.connectAttr(total + ".output1D", result + ".input")
            cmds.setAttr(result + ".conversionFactor", math.radians(1.0))
            result_plug = result + ".output"
        else:
            result = make("clamp", "Output")
            cmds.connectAttr(total + ".output1D", result + ".inputR")
            minimum, maximum = sorted((rest * 0.001, rest * 1000.0))
            cmds.setAttr(result + ".minR", minimum)
            cmds.setAttr(result + ".maxR", maximum)
            result_plug = result + ".outputR"

        # The manager reads these same message links for discovery and removal.
        cmds.addAttr(gain, longName="qcTransformTarget", attributeType="message")
        cmds.addAttr(gain, longName="qcTransformNodes", attributeType="message", multi=True)
        cmds.connectAttr(driver + ".message", gain + ".qcTransformTarget")
        for index, node in enumerate(nodes[1:]):
            cmds.connectAttr(node + ".message", "{}.qcTransformNodes[{}]".format(gain, index))
        cmds.connectAttr(result_plug, plug)
    except RuntimeError:
        if nodes:
            cmds.delete(nodes)
        cmds.deleteAttr(multiplier)
        raise
    return multiplier


def run():
    """Adds drives to selected corrective driver joints, in one Maya undo chunk."""
    selection = cmds.ls(selection=True, type="joint", long=True) or []
    drivers = [node for node in selection
               if cmds.objExists(node + ".isQuaternionSurfaceDriver") and
               cmds.getAttr(node + ".isQuaternionSurfaceDriver")]
    if not drivers:
        cmds.warning("请先选中要补充的修型驱动骨骼。")
        return []

    created = []
    updated = 0
    cmds.undoInfo(openChunk=True, chunkName="补接修型骨骼旋转和缩放")
    try:
        for driver in drivers:
            before = len(created)
            try:
                owner, input_plug = _rotation_input(driver)
                source = input_plug.rsplit(".", 1)[0]
                if any(cmds.objExists(source + "." + marker) for marker in (
                        "isQuaternionSurfaceDriver", "isQuaternionCorrectiveRoot",
                        "isQuaternionCorrectiveSkinJoint", "isQuaternionManualDriverRoot")):
                    raise RuntimeError("原输入来自修型层级，已跳过以避免循环。")
            except RuntimeError as error:
                cmds.warning("{}：{}".format(driver, error))
                continue
            for kind in ("rotate", "scale"):
                for axis in "XYZ":
                    try:
                        plug = _add_axis(driver, owner, input_plug, kind + axis)
                        if plug:
                            created.append(plug)
                    except RuntimeError as error:
                        cmds.warning("{}.{}{}：{}".format(driver, kind, axis, error))
            updated += len(created) > before
    finally:
        cmds.undoInfo(closeChunk=True)

    print("已为 {} 根驱动骨骼补接 {} 个旋转／缩放轴；已连接或锁定的轴保持原样。".format(
        updated, len(created)))
    return created


if __name__ == "__main__":
    run()
