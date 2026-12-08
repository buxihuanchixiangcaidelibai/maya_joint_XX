# -*- coding: utf-8 -*-
"""Check mesh self-intersections and try gains owned by one source joint."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
import math
from statistics import median

import maya.api.OpenMaya as om
import maya.api.OpenMayaAnim as oma
import maya.cmds as cmds

import QuaternionCorrectiveCreator as qcc


@dataclass(frozen=True)
class Reference:
    joint: str
    shape: str
    identities: tuple
    angles: dict
    topology: tuple
    triangles: tuple
    faces: tuple
    points: tuple


@dataclass(frozen=True)
class Gain:
    plug: str
    driver: str
    input: str
    angle: float
    value: float
    curve: str
    limits: tuple


@dataclass(frozen=True)
class Proposal:
    reference: Reference
    points: tuple
    angles: dict
    drivers: tuple
    before: dict
    after: dict
    changes: tuple
    vertices: tuple = ()


@dataclass(frozen=True)
class LocalShape:
    drivers: tuple
    contacts: tuple
    edges: tuple
    guard: tuple
    cell: float


def _path(node):
    return om.MSelectionList().add(node).getDagPath(0)


def selected_vertices(shape):
    """Copy the selected vertex IDs of the recorded mesh from Maya's selection."""
    selection = om.MGlobal.getActiveSelectionList()
    vertices = set()
    mesh_path = _path(shape)
    for index in range(selection.length()):
        try:
            path, component = selection.getComponent(index)
        except (RuntimeError, TypeError):
            continue
        if component.isNull() or not component.hasFn(om.MFn.kMeshVertComponent):
            continue
        if path != mesh_path:
            raise RuntimeError("请只选择记录的网格 {} 上的顶点。".format(qcc._short(shape)))
        vertex_component = om.MFnSingleIndexedComponent(component)
        if vertex_component.isComplete:
            vertices.update(range(vertex_component.getCompleteData()))
        else:
            vertices.update(vertex_component.getElements())
    if not vertices:
        raise RuntimeError("请在 Maya 中选择几个要检查的模型顶点。")
    return tuple(sorted(vertices))


def _shape(mesh):
    return mesh if cmds.nodeType(mesh) == "mesh" else qcc._mesh_shape(mesh)


def _mesh_points(mesh):
    return tuple((p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kObject))


def _angles(joint):
    return {"rotate" + axis: round(qcc._rotation_degrees(joint + ".rotate" + axis), 8) for axis in "XYZ"}


def _topology(mesh):
    return tuple(tuple(data) for data in mesh.getVertices())


def _scope(joint):
    root = qcc._corrective_root_for_source(joint, record_source=False)
    return tuple(qcc._surface_drivers_under_root(root))


def _skin_weights(shape, drivers):
    """Read actual weights so a trace influence cannot count as local support."""
    path = _path(shape)
    histories = cmds.ls(cmds.listHistory(shape, pruneDagObjects=True) or [], type="skinCluster") or []
    weighted = defaultdict(dict)
    skins = {}
    for driver in drivers:
        for skin in qcc._skin_joints_for_driver(driver):
            skins[_path(skin).fullPathName()] = driver
    for node in histories:
        skin_cluster = oma.MFnSkinCluster(om.MSelectionList().add(node).getDependNode(0))
        for influence in skin_cluster.influenceObjects():
            driver = skins.get(influence.fullPathName())
            if not driver:
                continue
            components, values = skin_cluster.getPointsAffectedByInfluence(influence)
            offset = 0
            for index in range(components.length()):
                component_path, component = components.getComponent(index)
                if component.isNull() or not component.hasFn(om.MFn.kMeshVertComponent):
                    continue
                vertices = om.MFnSingleIndexedComponent(component).getElements()
                if component_path.node() == path.node():
                    weights = weighted[driver]
                    for vertex, value in zip(vertices, values[offset:]):
                        if value > 1e-5:
                            weights[vertex] = max(weights.get(vertex, 0.0), value)
                offset += len(vertices)
    return weighted


def resolve_mesh(joint, mesh=""):
    if mesh:
        return _shape(mesh)
    # Infer the surface when this joint's corrective skin influences bind one mesh.
    candidates = set()
    for driver in _scope(joint):
        for skin in qcc._skin_joints_for_driver(driver):
            for cluster in cmds.listConnections(skin + ".worldMatrix[0]", source=False,
                                               destination=True, type="skinCluster") or []:
                for shape in cmds.skinCluster(cluster, query=True, geometry=True) or []:
                    candidates.add(_path(_shape(shape)).fullPathName())
    if len(candidates) == 1:
        return next(iter(candidates))
    raise RuntimeError("请先指定要检测的表面网格。")


def record_reference(joint, mesh=""):
    joint = _path(joint).fullPathName()
    shape = _path(resolve_mesh(joint, mesh)).fullPathName()
    weighted = _skin_weights(shape, _scope(joint))
    if not any(weighted.values()):
        raise RuntimeError("{} 的修型骨骼在此网格上没有有效蒙皮权重。".format(qcc._short(joint)))
    mesh_fn = om.MFnMesh(_path(shape))
    counts, vertex_ids = mesh_fn.getTriangles()
    triangles = tuple(tuple(vertex_ids[index:index + 3]) for index in range(0, len(vertex_ids), 3))
    faces = tuple(face for face, count in enumerate(counts) for _triangle in range(count))
    return Reference(joint, shape, tuple(cmds.ls([joint, shape], uuid=True)), _angles(joint),
                     _topology(mesh_fn), triangles, faces, _mesh_points(mesh_fn))


def _subtract(a, b):
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(a):
    norm = math.sqrt(_dot(a, a))
    return tuple(value / norm for value in a) if norm > 1e-15 else None


def _interval_overlap(a, b):
    return min(max(a), max(b)) - max(min(a), min(b))


def _plane_slice(points, signs, axis, epsilon):
    projected = [_dot(point, axis) for point in points]
    section = [value for value, sign in zip(projected, signs) if abs(sign) <= epsilon]
    for i, j in ((0, 1), (1, 2), (2, 0)):
        if signs[i] * signs[j] < 0:
            section.append((projected[j] * signs[i] - projected[i] * signs[j]) / (signs[i] - signs[j]))
    return section


def _triangle_overlap(a, b, epsilon):
    """Return intersection length or coplanar overlap width. Contact alone is allowed."""
    normal_a = _unit(_cross(_subtract(a[1], a[0]), _subtract(a[2], a[0])))
    normal_b = _unit(_cross(_subtract(b[1], b[0]), _subtract(b[2], b[0])))
    if normal_a is None or normal_b is None:
        return 0.0
    signs_a = [_dot(_subtract(point, b[0]), normal_b) for point in a]
    signs_b = [_dot(_subtract(point, a[0]), normal_a) for point in b]
    if max(map(abs, signs_a + signs_b)) <= epsilon:
        widths = []
        for triangle in (a, b):
            for i, j in ((0, 1), (1, 2), (2, 0)):
                axis = _unit(_cross(normal_a, _subtract(triangle[j], triangle[i])))
                if axis is None:
                    continue
                widths.append(_interval_overlap([_dot(point, axis) for point in a],
                                               [_dot(point, axis) for point in b]))
                if widths[-1] <= epsilon:
                    return 0.0
        return min(widths, default=0.0)
    if (min(signs_a) >= -epsilon or max(signs_a) <= epsilon or
            min(signs_b) >= -epsilon or max(signs_b) <= epsilon):
        return 0.0
    line = _unit(_cross(normal_a, normal_b))
    if line is None:
        return 0.0
    overlap = _interval_overlap(_plane_slice(a, signs_a, line, epsilon),
                                _plane_slice(b, signs_b, line, epsilon))
    return overlap if overlap > epsilon else 0.0


def _bounds(points):
    return tuple(min(axis) for axis in zip(*points)), tuple(max(axis) for axis in zip(*points))


def _near(a, b, epsilon):
    return all(a[0][axis] <= b[1][axis] + epsilon and b[0][axis] <= a[1][axis] + epsilon for axis in range(3))


def _intersections(reference, points, focus, cell, epsilon):
    triangles = reference.triangles
    focus_box = _bounds([points[vertex] for index in focus for vertex in triangles[index]])
    grid, boxes, vertices = defaultdict(list), {}, {}
    overflow = []

    def grid_ranges(box):
        return [range(math.floor((max(box[0][axis], focus_box[0][axis]) - epsilon) / cell),
                      math.floor((min(box[1][axis], focus_box[1][axis]) + epsilon) / cell) + 1) for axis in range(3)]

    for index, ids in enumerate(triangles):
        tri_points = tuple(points[vertex] for vertex in ids)
        box = _bounds(tri_points)
        if not _near(box, focus_box, epsilon):
            continue
        boxes[index], vertices[index] = box, tri_points
        ranges = grid_ranges(box)
        if math.prod(map(len, ranges)) > 256:
            overflow.append(index)
            continue
        for key in product(*ranges):
            grid[key].append(index)

    result = defaultdict(float)
    for index in focus:
        candidates = set(overflow)
        for key in product(*grid_ranges(boxes[index])):
            candidates.update(grid[key])
        for other in candidates:
            if (other == index or (other in focus and other < index) or
                    reference.faces[index] == reference.faces[other] or
                    any(vertex in triangles[other] for vertex in triangles[index]) or
                    not _near(boxes[index], boxes[other], epsilon)):
                continue
            overlap = _triangle_overlap(vertices[index], vertices[other], epsilon)
            if overlap:
                faces = tuple(sorted((reference.faces[index], reference.faces[other])))
                result[faces] += overlap
    return dict(result)


def _vertex_probes(reference, vertices):
    incident = defaultdict(list)
    for face, triangle in zip(reference.faces, reference.triangles):
        for vertex in triangle:
            if vertex in vertices:
                incident[vertex].append((face, triangle))
    probes = {}
    for vertex, entries in incident.items():
        neighbors = {other for _face, tri in entries for other in tri if other != vertex}
        if not neighbors:
            continue
        edge = median(math.dist(reference.points[vertex], reference.points[other]) for other in neighbors)
        probes[vertex] = (tuple(tri for _face, tri in entries), {face for face, _tri in entries}, max(edge, 1e-6))
    return probes


def _probe_ray(points, vertex, incident, edge):
    normals = [_cross(_subtract(points[b], points[a]), _subtract(points[c], points[a])) for a, b, c in incident]
    normal = _unit(tuple(sum(axis) for axis in zip(*normals)))
    if normal is None:
        return None
    # Tilt slightly to avoid ambiguous hits along the opposing triangulation seam.
    hint = (1, 0, 0) if abs(normal[0]) < 0.85 else (0, 1, 0)
    tangent = _unit(_cross(normal, hint))
    direction = _unit(tuple(n + 0.019 * t for n, t in zip(normal, tangent)))
    epsilon = edge * 1e-5
    origin = tuple(points[vertex][axis] + epsilon * normal[axis] for axis in range(3))
    return origin, direction, epsilon


def _vertex_crossings(mesh, points, probes):
    """Test each selected point for an exit through a nearby, non-incident surface."""
    accel = mesh.autoUniformGridParams()
    mesh.freeCachedIntersectionAccelerator()
    result = {}
    for vertex, (incident, excluded, edge) in probes.items():
        ray = _probe_ray(points, vertex, incident, edge)
        if ray is None:
            continue
        origin, direction, epsilon = ray
        hit = mesh.allIntersections(om.MFloatPoint(*origin), om.MFloatVector(*direction), om.MSpace.kObject,
                                    4.0 * edge, False, accelParams=accel, sortHits=True)
        if not hit:
            continue
        _positions, distances, faces, triangles, _bary1, _bary2 = hit
        for distance, face, triangle in zip(distances, faces, triangles):
            if distance <= epsilon or face in excluded:
                continue
            a, b, c = (points[index] for index in mesh.getPolygonTriangleVertices(face, triangle))
            surface = _unit(_cross(_subtract(b, a), _subtract(c, a)))
            facing = _dot(surface, direction) if surface else 0.0
            if abs(facing) < 1e-4:
                continue
            if facing > 0.0:
                result[vertex, face] = distance * facing
            break
    return result


def _ray_triangle(origin, direction, triangle, maximum, epsilon):
    a, b, c = triangle
    u, v = _subtract(b, a), _subtract(c, a)
    cross = _cross(direction, v)
    det = _dot(u, cross)
    if abs(det) < 1e-15:
        return None
    start = _subtract(origin, a)
    x = _dot(start, cross) / det
    if not -1e-6 <= x <= 1.0 + 1e-6:
        return None
    cross_start = _cross(start, u)
    y = _dot(direction, cross_start) / det
    if y < -1e-6 or x + y > 1.0 + 1e-6:
        return None
    distance = _dot(v, cross_start) / det
    normal = _unit(_cross(u, v))
    facing = _dot(normal, direction) if normal else 0.0
    return (distance, facing) if epsilon < distance <= maximum and abs(facing) >= 1e-4 else None


def _reference_crossings(reference, probes):
    """Evaluate the stored points directly, without creating or altering a Maya mesh."""
    triangles = [tuple(reference.points[vertex] for vertex in ids) for ids in reference.triangles]
    triangles = tuple((_bounds(triangle), triangle) for triangle in triangles)
    result = set()
    for vertex, (incident, excluded, edge) in probes.items():
        ray = _probe_ray(reference.points, vertex, incident, edge)
        if ray is None:
            continue
        origin, direction, epsilon = ray
        reach, exit_face = 4.0 * edge, None
        end = tuple(value + axis * reach for value, axis in zip(origin, direction))
        box = _bounds((origin, end))
        for face, (bounds, triangle) in zip(reference.faces, triangles):
            if face in excluded or not _near(box, bounds, epsilon):
                continue
            hit = _ray_triangle(origin, direction, triangle, reach, epsilon)
            if hit:
                reach, facing = hit
                exit_face = face if facing > 0.0 else None
        if exit_face is not None:
            result.add((vertex, exit_face))
    return result


def _mesh_neighbors(topology):
    neighbors = defaultdict(set)
    counts, vertices = topology
    start = 0
    for count in counts:
        face = vertices[start:start + count]
        start += count
        for a, b in zip(face, face[1:] + face[:1]):
            if a != b:
                neighbors[a].add(b)
                neighbors[b].add(a)
    return neighbors


def _local_shape(reference, points, weights, contacts, cell):
    """Rank the nearby, strongly weighted joints and sample their mesh footprint."""
    neighbors = _mesh_neighbors(reference.topology)
    patch = set(contacts)
    for _ring in range(3):
        patch.update(neighbor for vertex in tuple(patch) for neighbor in neighbors[vertex])

    to_object = _path(reference.shape).inclusiveMatrixInverse()
    ranked = []
    for driver, influence in weights.items():
        peak = max((influence.get(vertex, 0.0) for vertex in contacts), default=0.0)
        if peak < 0.002:
            continue
        position = om.MPoint(*cmds.xform(driver, query=True, worldSpace=True, translation=True)) * to_object
        distance = min(math.dist((position.x, position.y, position.z), points[vertex]) for vertex in contacts)
        if distance > 9.0 * cell:
            continue
        coverage = sum(influence.get(vertex, 0.0) for vertex in patch) / sum(influence.values())
        support = peak * (0.25 + math.sqrt(coverage)) / (1.0 + distance / (3.0 * cell))
        ranked.append((driver, distance, peak, support))
    if not ranked:
        return LocalShape((), tuple(contacts), (), (), cell)
    strongest = max(entry[2] for entry in ranked)
    meaningful = [entry for entry in ranked if entry[2] >= strongest * 0.18]
    nearest = min(entry[1] for entry in meaningful)
    nearby = [entry for entry in meaningful if entry[1] <= nearest + 2.5 * cell]
    drivers = tuple(entry[0] for entry in sorted(nearby, key=lambda entry: (-entry[3], entry[0]))[:2])

    edges = []
    for a in sorted(patch):
        for b in sorted(neighbors[a]):
            if b < a and b in patch:
                continue
            rest_length = math.dist(reference.points[a], reference.points[b])
            edges.append((a, b, max(rest_length, 0.35 * cell)))
    guard = set()
    for driver in drivers:
        influence = weights[driver]
        outside = sorted(influence.keys() - patch, key=lambda vertex: (-influence[vertex], vertex))
        guard.update(outside[:24])
    return LocalShape(drivers, tuple(sorted(contacts)), tuple(edges), tuple(sorted(guard)), cell)


def _shape_cost(original, trial, local):
    """Limit remote motion and changes in the displacement across neighboring edges."""
    vertices = set(local.contacts).union(local.guard)
    vertices.update(index for a, b, _length in local.edges for index in (a, b))
    delta = {index: _subtract(trial[index], original[index]) for index in vertices}
    travel = max(math.hypot(*delta[index]) for index in local.contacts)
    remote = max((math.hypot(*delta[index]) for index in local.guard), default=0.0)
    if travel < 1e-8 or travel > 1.5 * local.cell or remote > 0.35 * local.cell:
        return None

    gradients = [math.dist(delta[a], delta[b]) / length for a, b, length in local.edges]
    peak = max(gradients, default=0.0)
    if peak > 0.55:
        return None
    roughness = math.sqrt(sum(value * value for value in gradients) / max(len(gradients), 1))
    return 0.15 * travel + 0.55 * remote + local.cell * (0.45 * roughness + 0.15 * peak)


def _drives_only(gain, driver):
    """Reject computation nodes with numeric outputs that escape this joint."""
    utilities = {"addDoubleLinear", "clamp", "condition", "multDoubleLinear",
                 "multiplyDivide", "plusMinusAverage", "unitConversion"}
    found = False
    pending, seen = [gain], set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        connections = cmds.listConnections(node, source=False, destination=True, connections=True, plugs=True) or []
        for source, target in zip(connections[::2], connections[1::2]):
            if source.endswith(".message"):
                continue
            target_node = target.rsplit(".", 1)[0]
            if qcc._same_node(target_node, driver):
                found = True
            elif cmds.nodeType(target_node) in utilities:
                pending.append(target_node)
            else:
                return False
    return found


def _gains(joint, drivers, angles, neutral):
    """Only expose independent numeric gains on the selected source joint."""
    for driver in drivers:
        if qcc._driver_pose(driver):
            continue
        for plug in qcc._driver_multiplier_plugs(driver):
            owner, attribute = plug.rsplit(".", 1)
            if owner != joint or cmds.getAttr(plug, lock=True):
                continue
            destinations = qcc._multiplier_destinations(plug)
            if len(destinations) != 1:
                continue
            gain, socket = destinations[0].rsplit(".", 1)
            if socket != "input2" or not _drives_only(gain, driver):
                continue
            if abs(cmds.getAttr(gain + ".input1")) < 1e-8:
                continue
            angle_node = qcc._plug_source(gain + ".input1").rsplit(".", 1)[0]
            source = qcc._normalized_scene_plug(qcc._upstream_transform_channel(angle_node))
            if not qcc._curve_rotation_input(source):
                continue
            source_node, channel = source.rsplit(".", 1)
            if source_node != joint or abs(angles[channel] - neutral[channel]) < 1e-3:
                continue
            curve = qcc._multiplier_curve(plug)
            if curve:
                outputs = cmds.listConnections(curve + ".output", source=False, destination=True, plugs=True) or []
                converter = qcc._plug_source(curve + ".qcAngleConverter").rsplit(".", 1)[0]
                if ({qcc._normalized_scene_plug(output) for output in outputs} != {plug} or not converter or
                        qcc._normalized_scene_plug(qcc._plug_source(converter + ".input")) != source or
                        not math.isclose(cmds.getAttr(converter + ".conversionFactor"), math.degrees(1.0))):
                    continue
            elif qcc._plug_source(plug) or not cmds.getAttr(plug, settable=True):
                continue
            value = cmds.getAttr(plug)
            minimum = cmds.attributeQuery(attribute, node=owner, minimum=True) or [-math.inf]
            maximum = cmds.attributeQuery(attribute, node=owner, maximum=True) or [math.inf]
            yield Gain(plug, driver, source, angles[channel], value, curve, (minimum[0], maximum[0]))


def _validate(reference, joint):
    if not cmds.objExists(reference.shape) or not cmds.objExists(joint):
        raise RuntimeError("请重新记录默认姿势。")
    if tuple(cmds.ls([joint, reference.shape], uuid=True)) != reference.identities:
        raise RuntimeError("当前选中的关节与默认姿势的记录不同，请重新记录。")
    mesh = om.MFnMesh(_path(reference.shape))
    if _topology(mesh) != reference.topology:
        raise RuntimeError("网格拓扑已变化，请重新记录默认姿势。")
    return mesh


def analyze(reference, joint, limit, progress=None, vertices=None):
    joint = _path(joint).fullPathName()
    mesh = _validate(reference, joint)
    angles = _angles(joint)
    if all(abs(angles[axis] - reference.angles[axis]) < 1e-3 for axis in angles):
        raise RuntimeError("请先把所选关节转到要检查的角度。")
    weighted = _skin_weights(reference.shape, _scope(joint))
    affected = set().union(*weighted.values())
    vertex_ids = tuple(sorted(set(vertices))) if vertices is not None else ()
    if vertices is not None and (not vertex_ids or min(vertex_ids) < 0 or max(vertex_ids) >= mesh.numVertices):
        raise RuntimeError("所选顶点无效，请重新选择记录网格上的顶点。")
    if not affected:
        raise RuntimeError("当前网格上找不到所选关节的修型骨骼影响区域。")
    if vertex_ids:
        probes = _vertex_probes(reference, set(vertex_ids))
        if not probes:
            raise RuntimeError("所选顶点没有连接到可检测的面。")
        cell = median(edge for _incident, _excluded, edge in probes.values())
        neutral = _reference_crossings(reference, probes)

        def crossings(points):
            return {pair: depth for pair, depth in _vertex_crossings(mesh, points, probes).items() if pair not in neutral}

        def current_points():
            return mesh.getPoints(om.MSpace.kObject)

    else:
        focus = {index for index, tri in enumerate(reference.triangles) if affected.intersection(tri)}
        if not focus:
            raise RuntimeError("当前网格上找不到所选关节的修型骨骼影响区域。")
        cell = max(median(max(math.dist(reference.points[a], reference.points[b]) for a, b in
                              ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])))
                          for tri in (reference.triangles[index] for index in focus)), 1e-6)
        epsilon = max(cell * 1e-6, 1e-8)
        neutral = _intersections(reference, reference.points, focus, cell, epsilon)

        def crossings(points):
            return {pair: depth for pair, depth in _intersections(reference, points, focus, cell, epsilon).items()
                    if pair not in neutral}

        def current_points():
            return _mesh_points(mesh)

    current = current_points()
    points = tuple((point[0], point[1], point[2]) for point in current) if vertex_ids else current
    before = crossings(current)
    if not before:
        if vertex_ids:
            mesh.freeCachedIntersectionAccelerator()
        return Proposal(reference, points, angles, (), before, before, (), vertex_ids)
    collision_faces = ({face for _vertex, face in before} if vertex_ids else
                       {face for pair in before for face in pair})
    collision_vertices = {vertex for face, tri in zip(reference.faces, reference.triangles)
                          if face in collision_faces for vertex in tri}
    if vertex_ids:
        collision_vertices.update(vertex for vertex, _face in before)
    contact_drivers = [driver for driver, influence in weighted.items()
                       if collision_vertices.intersection(influence)]
    by_driver = defaultdict(list)
    for gain in _gains(joint, contact_drivers, angles, reference.angles):
        by_driver[gain.driver].append(gain)
    local = _local_shape(reference, points, {driver: weighted[driver] for driver in by_driver},
                         collision_vertices, cell)
    gains = tuple(gain for driver in local.drivers for gain in by_driver[driver])
    drivers = tuple(dict.fromkeys(gain.driver for gain in gains))
    if not gains:
        if vertex_ids:
            mesh.freeCachedIntersectionAccelerator()
        return Proposal(reference, points, angles, drivers, before, before, (), vertex_ids)

    modifier = om.MDGModifier()
    plugs = []
    for gain in gains:
        plug = om.MSelectionList().add(gain.plug).getPlug(0)
        upstream = plug.source()
        if not upstream.isNull:
            modifier.disconnect(upstream, plug)
        modifier.newPlugValueDouble(plug, gain.value)
        plugs.append(plug)

    values = [gain.value for gain in gains]
    best, score = before, (len(before), sum(before.values()))
    # Manual drives can move a vertex several mesh units for a one-unit gain.
    steps = (limit / 32, limit / 16, limit / 8, limit / 4, limit / 2, limit / 32)
    completed, total = 0, len(steps) * len(gains) * 4
    try:
        modifier.doIt()
        for step in steps:
            for _pass in range(2):
                suggestion = None
                used = sum(abs(value - gain.value) > 1e-8 for value, gain in zip(values, gains))
                for index, (gain, plug) in enumerate(zip(gains, plugs)):
                    current = values[index]
                    minimum = max(gain.limits[0], gain.value - limit)
                    maximum = min(gain.limits[1], gain.value + limit)
                    for trial in (max(minimum, current - step), min(maximum, current + step)):
                        completed += 1
                        if progress and not progress(completed, total):
                            raise RuntimeError("已取消碰撞试调。")
                        if abs(trial - current) < 1e-8:
                            continue
                        plug.setDouble(trial)
                        trial_points = current_points()
                        preservation = _shape_cost(points, trial_points, local)
                        if preservation is None:
                            continue
                        found = crossings(trial_points)
                        axes = used + (abs(trial - gain.value) > 1e-8) - (abs(current - gain.value) > 1e-8)
                        objective = len(found), sum(found.values()) + 0.5 * preservation + 0.008 * cell * axes
                        if objective < score:
                            suggestion = index, trial, found
                            score = objective
                    plug.setDouble(current)
                if suggestion is None:
                    break
                index, value, best = suggestion
                values[index] = value
                plugs[index].setDouble(value)
                if not best:
                    break
            if not best:
                break
    finally:
        modifier.undoIt()
        if vertex_ids:
            mesh.freeCachedIntersectionAccelerator()

    changes = tuple((gain, value) for gain, value in zip(gains, values) if abs(gain.value - value) > 1e-8)
    return Proposal(reference, points, angles, drivers, before, best, changes, vertex_ids)


def apply_proposal(proposal, joint):
    """Write gains only at the tested pose, using the existing gradient editor's curves."""
    joint = _path(joint).fullPathName()
    reference = proposal.reference
    mesh = _validate(reference, joint)
    current = _mesh_points(mesh)
    if (_angles(joint) != proposal.angles or
            any(math.dist(a, b) > 1e-7 for a, b in zip(current, proposal.points))):
        raise RuntimeError("姿势或网格已变化，请在当前姿势重新试调。")
    affected = set(proposal.drivers).intersection(_scope(joint))
    allowed = {gain.plug: gain for gain in _gains(joint, sorted(affected), proposal.angles, reference.angles)}
    if any(allowed.get(gain.plug) != gain for gain, _value in proposal.changes):
        raise RuntimeError("修型骨骼的倍率或连接已变化，请重新试调。")

    for gain, value in proposal.changes:
        curve = gain.curve
        if not curve:
            neutral = reference.angles[gain.input.rsplit(".", 1)[-1]]
            curve = qcc._create_multiplier_curve(gain.plug, gain.input, [neutral, gain.angle])
        keys = cmds.keyframe(curve, query=True, floatChange=True) or []
        existing = next((index for index, angle in enumerate(keys) if abs(angle - gain.angle) < 1e-6), None)
        if existing is None:
            cmds.setKeyframe(curve, float=gain.angle, value=value, inTangentType="auto", outTangentType="auto")
        else:
            cmds.keyframe(curve, edit=True, index=(existing, existing), valueChange=value)
