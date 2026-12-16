from pathlib import Path
import json
import math
import os
import re
import tempfile
import traceback
import xml.etree.ElementTree as ET

import maya.cmds as cmds
import maya.mel as mel

VERSION = '2.2.0'
META_ATTR = 'mocapPrepInfo'
REQUIRED = {'Hips', 'Spine', 'Head', 'LeftUpLeg', 'LeftLeg', 'LeftFoot',
            'RightUpLeg', 'RightLeg', 'RightFoot', 'LeftArm', 'LeftForeArm',
            'LeftHand', 'RightArm', 'RightForeArm', 'RightHand'}
ROTATIONS = ('rotateX', 'rotateY', 'rotateZ')
TRS = ROTATIONS + ('translateX', 'translateY', 'translateZ', 'scaleX', 'scaleY', 'scaleZ')
_DIALOG = None


class PrepError(RuntimeError):
    pass


def _mel_string(value):
    return json.dumps(str(value), ensure_ascii=False)


def default_template():
    filename = globals().get('__file__')
    candidate = Path(filename).resolve().with_name('MOCAP_def.xml') if filename else None
    if candidate and candidate.is_file():
        return str(candidate)
    return ''


PATH_KEYS = ('mocap_definition', 'character_definition', 'character_controls')


def settings_path():
    """Store paths only in Maya's per-user scripts directory."""
    return Path(cmds.internalVar(userScriptDir=True)) / 'Mocap_Setup_paths.json'


def load_paths():
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('Expected a JSON object')
        return {key: data[key] for key in PATH_KEYS if isinstance(data.get(key), str)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        cmds.warning('Could not load XML paths from {}: {}'.format(path, exc))
        return {}


def save_paths(paths):
    path = settings_path()
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=str(path.parent),
                                         prefix='.Mocap_Setup_', delete=False) as stream:
            temp = Path(stream.name)
            json.dump({k: paths[k] for k in PATH_KEYS}, stream, indent=2, ensure_ascii=False)
            stream.write('\n')
        os.replace(temp, path)
        return True
    except OSError as exc:
        cmds.warning('Could not save XML paths to {}: {}'.format(path, exc))
        return False
    finally:
        if temp and temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def read_mapping(path):
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError) as exc:
        raise PrepError('Cannot read definition file: {}'.format(exc)) from exc
    mapping = {}
    for item in tree.findall('./match_list/item'):
        slot, bone = item.get('key', '').strip(), item.get('value', '').strip()
        if not bone:
            continue  # Empty optional slots must stay unassigned.
        if not slot or slot in mapping:
            raise PrepError('Empty or duplicate XML slot: ' + slot)
        mapping[slot] = bone
    if not mapping.get('Reference'):
        raise PrepError('Definition must include Reference → Root.')
    # Maya's exported template normally already omits the character prefix.
    ref = mapping['Reference']
    if ref != 'Root' and ref.endswith('_Root'):
        old_prefix = ref[:-len('Root')]
        if not all(bone.startswith(old_prefix) for bone in mapping.values()):
            raise PrepError('Inconsistent XML prefixes. Export the template without character prefixes.')
        mapping = {slot: bone[len(old_prefix):] for slot, bone in mapping.items()}
    missing = REQUIRED.difference(mapping)
    if missing:
        raise PrepError('Required HumanIK slots missing from XML: ' + ', '.join(sorted(missing)))
    return mapping


def _leaf(node):
    return node.rsplit('|', 1)[-1]


def inspect_selection(template_path, root=None):
    mapping = read_mapping(template_path)
    selected = cmds.ls(root, long=True) if root else cmds.ls(selection=True, long=True)
    if len(selected or []) != 1 or not cmds.objectType(selected[0], isAType='transform'):
        raise PrepError('Select one mocap Root joint or transform.')
    root = selected[0]
    leaf = _leaf(root)
    namespace, sep, bare = leaf.rpartition(':')
    namespace = namespace + ':' if sep else ''
    bare = bare if sep else leaf
    suffix = mapping['Reference']
    if bare != suffix and not bare.endswith('_' + suffix):
        raise PrepError('Select the top mocap Root ending in {}.'.format(suffix))
    prefix = bare[:-len(suffix)]
    joints = cmds.listRelatives(root, allDescendents=True, type='joint', fullPath=True) or []
    nodes = [root] + sorted(set(joints).difference([root]))
    if len(nodes) < 2:
        raise PrepError('No joints found under the selected Root.')
    by_leaf = {}
    for node in nodes:
        by_leaf.setdefault(_leaf(node), []).append(node)
    resolved, errors = {}, []
    for slot, bone in mapping.items():
        expected = namespace + prefix + bone
        found = by_leaf.get(expected, [])
        if len(found) != 1:
            errors.append('{} → {} ({})'.format(slot, expected, 'missing' if not found else 'ambiguous name'))
        else:
            resolved[slot] = found[0]
    if errors:
        raise PrepError('Mapping check failed:\n' + '\n'.join(errors))
    if len(set(resolved.values())) != len(resolved):
        raise PrepError('XML assigns the same joint to multiple HumanIK slots.')
    times = cmds.keyframe(nodes, q=True, timeChange=True) or []
    label = namespace + prefix.rstrip('_')
    char_name = re.sub(r'[^A-Za-z0-9_]', '_', label).strip('_') or 'Mocap'
    if char_name[0].isdigit():
        char_name = 'Mocap_' + char_name
    return {'root': root, 'nodes': nodes, 'namespace': namespace, 'prefix': prefix,
            'character_name': char_name + '_HIK', 'mapping': resolved,
            'key_range': (min(times), max(times)) if times else None}


def _metadata(root):
    if not cmds.attributeQuery(META_ATTR, node=root, exists=True):
        return None
    try:
        return json.loads(cmds.getAttr(root + '.' + META_ATTR) or '{}')
    except (ValueError, TypeError) as exc:
        raise PrepError('Cannot read the Root prep record. Check its mocapPrepInfo attribute.') from exc


def _existing_characters(info):
    found = set()
    for node in info['nodes']:
        found.update(cmds.listConnections(node, type='HIKCharacterNode') or [])
    return sorted(found)


def _check_editable(info):
    for node in info['nodes']:
        if cmds.referenceQuery(node, isNodeReferenced=True):
            raise PrepError('Import the reference before processing: ' + node)
        if cmds.lockNode(node, q=True, lock=True)[0]:
            raise PrepError('Locked node: ' + node)
        for attr in TRS:
            plug = node + '.' + attr
            if cmds.getAttr(plug, lock=True):
                raise PrepError('Locked attribute: ' + plug)
            inputs = cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
            for source in inputs:
                source_node = source.split('.')[0]
                if cmds.nodeType(source_node) not in ('animCurveTA', 'animCurveTL', 'animCurveTT', 'animCurveTU'):
                    raise PrepError('Bake animation layers, constraints or drivers first: ' + plug)
    curves = sorted(set(cmds.keyframe(info['nodes'], q=True, name=True) or []))
    allowed = set(info['nodes'])
    for curve in curves:
        if cmds.nodeType(curve) not in ('animCurveTA', 'animCurveTL', 'animCurveTT', 'animCurveTU'):
            raise PrepError('Bake non-time animation curves first: ' + curve)
        source = cmds.listConnections(curve + '.input', source=True, destination=False) or []
        if any(cmds.nodeType(n) != 'time' for n in source):
            raise PrepError('Bake time remapping first: ' + curve)
        if cmds.referenceQuery(curve, isNodeReferenced=True) or cmds.lockNode(curve, q=True, lock=True)[0]:
            raise PrepError('Referenced or locked animation curve: ' + curve)
        for destination in cmds.listConnections(curve + '.output', source=False, destination=True) or []:
            paths = cmds.ls(destination, long=True) or []
            if not paths or any(path not in allowed for path in paths):
                raise PrepError('Curve also drives nodes outside this character: ' + curve)
    return curves


def _prepare(info, curves, target, source, pre_roll):
    offset, pose_time = target - source, target - pre_roll
    # Insert the trim boundary before cutting, keeping the selected frame's pose.
    for curve in curves:
        keys = cmds.keyframe(curve, q=True, timeChange=True) or []
        if keys and source not in keys:
            if min(keys) < source < max(keys):
                cmds.setKeyframe(curve, time=source, insert=True)
            else:
                value = cmds.keyframe(curve, q=True, eval=True, time=(source, source))[0]
                cmds.setKeyframe(curve, time=source, value=value)
        if keys:
            # Removing an earlier key recalculates spline/auto tangents at an
            # existing trim boundary. Freeze that boundary before editing so
            # subframe motion after the new start remains identical.
            time_range = (source, source)
            tangents = {flag: cmds.keyTangent(curve, q=True, time=time_range, **{flag: True})[0]
                        for flag in ('inAngle', 'outAngle', 'inWeight', 'outWeight',
                                     'inTangentType', 'outTangentType')}
            weighted = bool(cmds.keyTangent(curve, q=True, weightedTangents=True)[0])
            cmds.keyTangent(curve, e=True, time=time_range, lock=False)
            if weighted:
                cmds.keyTangent(curve, e=True, time=time_range, weightLock=False)
            in_weight = {'inWeight': tangents['inWeight']} if weighted else {}
            out_weight = {'outWeight': tangents['outWeight']} if weighted else {}
            cmds.keyTangent(curve, e=True, time=time_range, inTangentType='fixed',
                            inAngle=tangents['inAngle'], **in_weight)
            if tangents['outTangentType'] not in ('step', 'stepnext'):
                cmds.keyTangent(curve, e=True, time=time_range, outTangentType='fixed',
                                outAngle=tangents['outAngle'], **out_weight)
    if curves:
        cmds.keyframe(curves, edit=True, relative=True, timeChange=offset, animation='objects')
        # Explicit earliest key includes negative and fractional pre-start keys.
        lower = info['key_range'][0] + offset
        if lower < target:
            cmds.cutKey(curves, time=(lower, target), includeUpperBound=False,
                        option='keys', clear=True, animation='objects')
    # Protect the first motion value on every rotation channel, including unkeyed bones.
    cmds.currentTime(target, update=True)
    for node in info['nodes']:
        for attr in ROTATIONS:
            plug = node + '.' + attr
            value = cmds.getAttr(plug)
            cmds.setKeyframe(node, attribute=attr, time=target, value=value,
                             insert=bool(cmds.keyframe(plug, q=True, keyframeCount=True)))
            cmds.setKeyframe(node, attribute=attr, time=pose_time, value=0.0)
    end = max(target, info['key_range'][1] + offset)
    cmds.playbackOptions(animationStartTime=pose_time, animationEndTime=end, minTime=target, maxTime=end)
    cmds.currentTime(pose_time, update=True)
    metadata = {'version': VERSION, 'source_start': source, 'start': target,
                'pose': pose_time, 'end': end, 'time_unit': cmds.currentUnit(q=True, time=True)}
    if not cmds.attributeQuery(META_ATTR, node=info['root'], exists=True):
        cmds.addAttr(info['root'], longName=META_ATTR, dataType='string')
    cmds.setAttr(info['root'] + '.' + META_ATTR, json.dumps(metadata), type='string')
    return metadata


def _load_hik():
    for plugin in ('mayaHIK', 'mayaCharacterization', 'retargeterNodes'):
        if not cmds.pluginInfo(plugin, q=True, loaded=True):
            cmds.loadPlugin(plugin, quiet=True)
    for script in ('hikGlobalUtils.mel', 'hikCharacterControlsUI.mel',
                   'hikDefinitionOperations.mel'):
        mel.eval('source {};'.format(_mel_string(script)))


def _create_hik(info):
    name = info['character_name']
    if cmds.objExists(name):
        index = 2
        while cmds.objExists(name + '_' + str(index)):
            index += 1
        name += '_' + str(index)
    character = mel.eval('hikCreateCharacter({});'.format(_mel_string(name)))
    for slot, node in info['mapping'].items():
        node_id = mel.eval('hikGetNodeIdFromName({});'.format(_mel_string(slot)))
        if node_id < 0:
            raise PrepError('Unknown HumanIK slot: ' + slot)
        mel.eval('setCharacterObject({}, {}, {}, 0);'.format(
            _mel_string(node), _mel_string(character), node_id))
    mel.eval('hikSetCurrentCharacter({});'.format(_mel_string(character)))
    if not mel.eval('hikValidateSkeleton({});'.format(_mel_string(character))):
        raise PrepError('Required HumanIK bones failed validation.')
    # The pose validator lives inside Maya's characterization widget. In batch
    # mode its status can misleadingly be 0 even for an empty definition.
    if cmds.about(batch=True):
        raise PrepError('HumanIK pose validation requires the Maya GUI. Use Prepare Animation in batch mode.')
    mel.eval('hikUpdateDefinitionUI();')
    active = mel.eval('characterizationToolUICmd -query -currentcharname;')
    if active != character:
        raise PrepError('Pose validator unavailable. Open HumanIK and try again.')
    status = int(mel.eval('characterizationToolUICmd -query -curcharstatus;'))
    if status not in (0, 2, 4):
        raise PrepError('HumanIK pose validation failed (status {}). Check the zero pose and mapping.'.format(status))
    mel.eval('hikCharacterLock({}, 1, 1);'.format(_mel_string(character)))
    if not cmds.getAttr(character + '.InputCharacterizationLock'):
        raise PrepError('Cannot lock HumanIK. Check that the zero frame is a valid T-pose.')
    if status in (2, 4):
        cmds.warning('HumanIK locked with pose warnings. Check the yellow markers in Definition.')
    return character, status


def run_setup(template_path, target=1001, pre_roll=11, source_mode='current',
              prepare=True, characterize=True, root=None):
    """Process one selected raw skeleton. source_mode: 'current' or 'first'.

    All edits form one undo operation. An error rolls the operation back.
    Existing character definitions and previously prepared motion are rejected.
    """
    if not prepare and not characterize:
        raise PrepError('Select at least one operation.')
    if not cmds.undoInfo(q=True, state=True):
        raise PrepError('Enable Undo in Maya preferences before processing.')
    info = inspect_selection(template_path, root)
    previous = _metadata(info['root'])
    existing = _existing_characters(info)
    if existing:
        raise PrepError('Skeleton already assigned to HumanIK: {}. No changes made.'.format(', '.join(existing)))
    curves = _check_editable(info)
    if prepare:
        target, pre_roll = float(target), float(pre_roll)
        if not math.isfinite(target) or not math.isfinite(pre_roll) or pre_roll <= 0:
            raise PrepError('Start frame must be finite and pre-roll must be greater than 0.')
        if previous:
            raise PrepError('Root already prepared. Undo or reimport the FBX, or use Define HumanIK.')
        if not info['key_range'] or not curves:
            raise PrepError('No animation keys found.')
        if source_mode not in ('current', 'first'):
            raise PrepError('source_mode must be current or first.')
        source = float(cmds.currentTime(q=True)) if source_mode == 'current' else info['key_range'][0]
        if source < info['key_range'][0] - 1e-6 or source > info['key_range'][1] + 1e-6:
            raise PrepError('Current frame is outside the animation range. Move to a valid frame or select First Keyframe.')
        for curve in curves:
            first = min(cmds.keyframe(curve, q=True, timeChange=True))
            if first > source + 1e-6:
                raise PrepError('A channel starts after the source frame. Bake a uniform range or choose a later source frame: ' + curve)
    if characterize:
        if cmds.about(batch=True):
            raise PrepError('HumanIK pose validation requires the Maya GUI. Use Prepare Animation in batch mode.')
        _load_hik()
        mel.eval('hikCreateCharacterControlsDockableWindow();')
        for slot in info['mapping']:
            if mel.eval('hikGetNodeIdFromName({});'.format(_mel_string(slot))) < 0:
                raise PrepError('Unknown HumanIK slot: ' + slot)
    selection = cmds.ls(selection=True, long=True) or []
    old_time = cmds.currentTime(q=True)
    old_range = {key: cmds.playbackOptions(q=True, **{key: True}) for key in
                 ('animationStartTime', 'animationEndTime', 'minTime', 'maxTime')}
    auto_key = cmds.autoKeyframe(q=True, state=True)
    result = {'info': info, 'character': None, 'motion': previous, 'hik_status': None}
    cmds.undoInfo(openChunk=True, chunkName='OptiTrack Motion Prep')
    failed = False
    try:
        cmds.autoKeyframe(state=False)
        if prepare:
            result['motion'] = _prepare(info, curves, target, source, pre_roll)
        elif characterize and previous:
            if previous.get('time_unit') != cmds.currentUnit(q=True, time=True):
                raise PrepError('Scene frame rate changed after prep. Restore the original frame rate before defining HumanIK.')
            cmds.currentTime(previous['pose'], update=True)
        if characterize:
            result['character'], result['hik_status'] = _create_hik(info)
        cmds.select(info['root'], replace=True)
    except Exception:
        failed = True
        raise
    finally:
        cmds.autoKeyframe(state=auto_key)
        cmds.undoInfo(closeChunk=True)
        if failed:
            cmds.undo()
            cmds.playbackOptions(**old_range)
            cmds.currentTime(old_time, update=True)
            if selection:
                cmds.select(selection, replace=True)
            else:
                cmds.select(clear=True)
    return result



# Character workflow. Only an existing rig with a Custom Rig mapping is supported.
def _hik(proc, *args):
    values = [str(a) if isinstance(a, int) else _mel_string(a) for a in args]
    return mel.eval('{}({});'.format(proc, ', '.join(values)))


def _character_tools():
    _load_hik()
    for script in ('hikCharacterControlsUtils', 'hikDefinitionUtils', 'hikSkeletonUtils',
                   'hikInputSourceUtils', 'retargeter', 'hikCustomRigOperations',
                   'hikCustomRigUI', 'hikBakeOperation'):
        mel.eval('source "{}.mel";'.format(script))
    if not cmds.about(batch=True):
        mel.eval('hikCreateCharacterControlsDockableWindow();')


def _xml(path, label):
    if not path:
        raise PrepError('Choose a {} XML file.'.format(label))
    try:
        return ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError) as exc:
        raise PrepError('Cannot read {} XML: {}'.format(label, exc)) from exc


def _unique_path(node):
    paths = cmds.ls(node, long=True) or []
    if len(paths) != 1:
        raise PrepError('Missing or ambiguous scene node: ' + node)
    return paths[0]


def _bare(node):
    return _leaf(node).rsplit(':', 1)[-1]


def _target_nodes(root, namespace):
    if not root:
        raise PrepError('Select the target rig group and click Use Selection.')
    root = _unique_path(root)
    if not cmds.objectType(root, isAType='transform'):
        raise PrepError('Select a rig group, joint or controller.')
    if namespace:
        ns = _leaf(root).rpartition(':')[0]
        if not ns:
            raise PrepError('No namespace on this selection. Use the top rig group and Hierarchy.')
        nodes = cmds.ls(ns + ':*', type='transform', long=True) or []
    else:
        nodes = cmds.ls(root, dag=True, type='transform', long=True) or []
    if len(nodes) < 2:
        raise PrepError('No rig found. Choose the group containing both bones and controls, or use Namespace.')
    index = {}
    for node in nodes:
        index.setdefault(_bare(node), set()).add(node)
    return root, index


def _resolve(index, value, label, prefix=''):
    name = prefix + _bare(value)
    found = index.get(name, set())
    if len(found) == 1:
        return next(iter(found))
    reason = 'Ambiguous' if found else 'Missing'
    raise PrepError('{} {}: {}. Check the selected rig and XML.'.format(reason, label, name))


def _read_target(root, definition, controls, namespace=False, prefix=''):
    root, index = _target_nodes(root, namespace)
    bones = _xml(definition, 'skeleton definition')
    rig = _xml(controls, 'Custom Rig mapping')
    if not bones.findall('./match_list/item'):
        raise PrepError('Skeleton XML must be a HumanIK Definition with a match_list.')
    if rig.tag != 'HIKRetargeter' or not rig.findall('MappedRetargeter'):
        raise PrepError('Controls XML must be a non-empty HumanIK Custom Rig mapping.')
    mapping = {}
    for item in bones.findall('./match_list/item'):
        slot, value = item.get('key', '').strip(), item.get('value', '').strip()
        if not value:
            continue
        if not slot or slot in mapping or _hik('hikGetNodeIdFromName', slot) < 0:
            raise PrepError('Unknown or duplicate HumanIK slot: ' + slot)
        mapping[slot] = _resolve(index, value, 'bone for ' + slot, prefix)
    missing = REQUIRED.difference(mapping)
    if missing:
        raise PrepError('Missing skeleton slots: ' + ', '.join(sorted(missing)))
    if len(set(mapping.values())) != len(mapping):
        raise PrepError('One target bone is assigned to multiple slots.')

    # Resolve the saved names inside this character only. Never rewrite the files.
    # Keep the exported offsets, mapping IDs and translation/rotation choices.
    expected, channels, ids = {}, set(), {}
    for item in rig.findall('MappedRetargeter'):
        data = item.attrib
        body, kind = data.get('body', ''), data.get('type', '')
        if body not in mapping or kind not in ('R', 'T') or (body, kind) in expected:
            raise PrepError('Invalid or repeated control mapping: {} {}'.format(body, kind))
        if data.get('className') not in ('DefaultRetargeter', 'PivotRetargeter'):
            raise PrepError('Unsupported Custom Rig mapping class on ' + body)
        mid = data.get('id', '')
        if not mid.isdecimal() or int(mid) < 1 or ids.setdefault(int(mid), body) != body:
            raise PrepError('Invalid Custom Rig ID on ' + body)
        matrix = data.get('matrixSource', '').rsplit('.', 1)[-1]
        if matrix != body + 'GX':
            raise PrepError('Unexpected matrix source for ' + body + ': ' + matrix)
        bone = mapping[body]
        if _bare(data.get('destSkel', '')) not in (_bare(bone), _bare(bone)[len(prefix):]):
            raise PrepError('Skeleton and control files disagree on ' + body + '.')
        ctrl = _resolve(index, data.get('destRig', ''), 'controller for ' + body)
        if ctrl in mapping.values():
            raise PrepError('A mapped controller is a definition bone: ' + ctrl)
        if (ctrl, kind) in channels:
            raise PrepError('Multiple mappings drive the same channel: ' + ctrl + ' ' + kind)
        channels.add((ctrl, kind))
        offsets = tuple(float(data.get('offset' + axis, 0)) for axis in 'XYZ')
        if not all(math.isfinite(v) for v in offsets):
            raise PrepError('Non-finite offset for ' + body)
        data.update(destRig=ctrl, destSkel=bone, matrixSource=matrix, name=matrix + kind)
        expected[body, kind] = (ctrl, bone, offsets)
    label = _leaf(root).rpartition(':')[0] or _bare(root)
    label = re.sub('[^A-Za-z0-9_]', '_', label).strip('_') or 'Character'
    if label[0].isdigit():
        label = 'Character_' + label
    return dict(root=root, mapping=mapping, character_name=label + '_HIK', rig=rig,
                expected=expected, nodes=list(mapping.values()))


def _find_character(info):
    names = _existing_characters(info)
    if not names:
        return None
    if len(names) != 1:
        raise PrepError('Target bones belong to multiple HumanIK definitions: ' + ', '.join(names))
    name = names[0]
    if not cmds.getAttr(name + '.InputCharacterizationLock'):
        raise PrepError('Existing HumanIK definition is unlocked: ' + name)
    for slot, bone in info['mapping'].items():
        found = _hik('hikGetSkNode', name, _hik('hikGetNodeIdFromName', slot))
        if not found or _unique_path(found) != bone:
            raise PrepError('Existing definition differs at {}. Check the target and skeleton XML.'.format(slot))
    if _hik('hikHasControlRig', name):
        raise PrepError('This character already has a standard Control Rig. A Custom Rig is required.')
    return name


def _connected(plug):
    found = cmds.listConnections(plug, source=True, destination=False) or []
    if len(found) != 1:
        raise PrepError('Broken Custom Rig connection: ' + plug)
    return _unique_path(found[0])


def _verify_rig(name, info):
    rig = _hik('RetargeterGetName', name)
    if not rig:
        return None
    mapped = cmds.listConnections(rig + '.mappings', source=True, destination=False) or []
    expected = info['expected']
    if len(mapped) != len(expected):
        raise PrepError('Existing Custom Rig mapping count differs from the supplied XML.')
    seen = set()
    state = _hik('hikGetStateToGlobalSk', name, 0)
    if not state or _connected(rig + '.source') != state:
        raise PrepError('The Custom Rig is missing its HumanIK state connection.')
    for node in mapped:
        body = cmds.getAttr(node + '.bodyPart')
        kind = 'TR'[cmds.getAttr(node + '.type')]
        key = (body, kind)
        if key not in expected or key in seen:
            raise PrepError('Unexpected Custom Rig mapping: {} {}'.format(*key))
        seen.add(key)
        ctrl, bone, offsets = expected[key]
        if (_connected(node + '.destinationRig') != ctrl or
                _connected(node + '.destinationSkeleton') != bone or
                not cmds.isConnected(state + '.' + body + 'GX', node + '.matrixSource') or
                any(not math.isclose(a, b, abs_tol=1e-5, rel_tol=1e-6)
                    for a, b in zip(offsets, cmds.getAttr(node + '.offset')[0]))):
            raise PrepError('Existing mapping or offset differs for {} {}. No mapping was replaced.'.format(*key))
    return rig


def _assign_controls(name, info):
    from maya.app.hik.retargeter import HIKRetargeter
    # Use Maya's own XML reader and graph builder after adapting instance names.
    xml = info['rig']
    xml.set('dest', name)
    bridge = HIKRetargeter()
    if not bridge.fromXML(xml, name):
        raise PrepError('Maya refused the Custom Rig mapping.')
    graph = bridge.toGraph()
    del bridge
    if not graph or _verify_rig(name, info) != graph:
        raise PrepError('Maya did not create the requested Custom Rig.')
    if not cmds.about(batch=True):
        _hik('hikUpdateCharacterList')
        _hik('hikUpdateCustomRigUI')
        _hik('hikUpdateSourceList')
    return graph


def _plugs(info):
    return [ctrl + ('.rotate' if kind == 'R' else '.translate')
            for (_, kind), (ctrl, _, _) in info['expected'].items()]


def _check_channels(info):
    keyed = {}
    for compound in _plugs(info):
        for axis in 'XYZ':
            plug = compound + axis
            if cmds.getAttr(plug, lock=True):
                raise PrepError('Locked controller channel: ' + plug)
            incoming = cmds.listConnections(plug, s=True, d=False, plugs=True,
                                            skipConversionNodes=False) or []
            if not incoming:
                continue
            curve = incoming[0].split('.')[0]
            if (len(incoming) != 1 or cmds.nodeType(curve) not in ('animCurveTA', 'animCurveTL')
                    or cmds.referenceQuery(curve, isNodeReferenced=True)
                    or cmds.lockNode(curve, query=True, lock=True)[0]
                    or len(cmds.listConnections(incoming[0], s=False, d=True, plugs=True) or []) != 1
                    or any(cmds.nodeType(n) != 'time' for n in
                           cmds.listConnections(curve + '.input', s=True, d=False) or [])):
                raise PrepError('Controller has a driver, layer or shared curve: ' + plug)
            keyed[plug] = incoming[0]
    return keyed


def _source_check(source, info, target):
    if not source or source not in (cmds.ls(type='HIKCharacterNode') or []):
        raise PrepError('Choose a mocap source from the scene. Refresh after importing it.')
    if source == target:
        raise PrepError('The mocap source and the target must be different.')
    if not cmds.getAttr(source + '.InputCharacterizationLock') or not _hik('hikValidateSkeleton', source):
        raise PrepError('The mocap source must have a valid, locked HumanIK definition.')
    hips = _hik('hikGetSkNode', source, 1)
    if not hips:
        raise PrepError('Missing source hips.')
    if _unique_path(hips) in info['nodes']:
        raise PrepError('Mocap source and target share bones.')


def _bake_custom(name, rig, source, info, frames, keyed):
    # Maya's custom rig cleanup can delete old pairBlend curves, including
    # out-of-range keys. Park direct curves and merge only baked samples back.
    for plug, old in keyed.items():
        cmds.disconnectAttr(old, plug)
    cmds.currentTime(frames[0], update=True)
    _hik('hikSetCharacterInput', name, source)
    if not _hik('RetargeterIsConnected', rig) or _hik('hikGetCharacterInputString', name) != source:
        raise PrepError('HumanIK could not connect the selected mocap source.')
    plugs = _plugs(info)
    axes = [p + a for p in plugs for a in 'XYZ']
    for plug in axes:
        if not cmds.connectionInfo(plug, isDestination=True):
            raise PrepError('HumanIK did not drive ' + plug)
    _hik('hikBakeCharacterPre', name)
    count = cmds.bakeResults(plugs, animation='objects', time=frames, simulation=True,
                             sampleBy=1, oversamplingRate=1, shape=False, hierarchy='none',
                             disableImplicitControl=True, preserveOutsideKeys=True,
                             sparseAnimCurveBake=False, minimizeRotation=True)
    _hik('hikBakeCharacterPost', name)
    if not count or _hik('RetargeterIsConnected', rig):
        raise PrepError('Custom Rig bake did not finish.')
    for plug, old in keyed.items():
        new = cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
        if len(new) != 1 or cmds.nodeType(new[0].split('.')[0]) not in ('animCurveTA', 'animCurveTL'):
            raise PrepError('No baked curve for ' + plug)
        temp = new[0].split('.')[0]
        if not cmds.copyKey(temp, time=frames, clipboard='api', animation='objects'):
            raise PrepError('Cannot transfer baked keys for ' + plug)
        cmds.disconnectAttr(new[0], plug)
        cmds.connectAttr(old, plug)
        if not cmds.pasteKey(old.split('.')[0], time=frames, option='replace',
                             clipboard='api', animation='objects'):
            raise PrepError('Cannot restore animation outside the bake range for ' + plug)
        cmds.delete(temp)
    for plug in axes:
        times = cmds.keyframe(plug, q=True, time=frames, timeChange=True) or []
        if (len(times) < int(frames[1] - frames[0]) + 1 or
                not math.isclose(times[0], frames[0], abs_tol=0.001) or
                not math.isclose(times[-1], frames[1], abs_tol=0.001)):
            raise PrepError('Incomplete bake on ' + plug)
    return len(axes)

def run_character(root, definition, controls, source=None, step='all', namespace=False,
                  prefix='', frames=None, replace_keys=False):
    """Use both XMLs for each step. 'all' resumes verified setup, then bakes.
    The current target pose is the stance. Frames default to the playback range.
    """
    if step not in ('check', 'skeleton', 'controls', 'bake', 'all'):
        raise PrepError('Unknown Character action.')
    if not cmds.undoInfo(q=True, state=True):
        raise PrepError('Enable Undo before setting up a character.')
    if cmds.about(batch=True) and step != 'check':
        raise PrepError('Open Maya to run HumanIK setup and baking.')
    selection = cmds.ls(selection=True, long=True) or []
    time = cmds.currentTime(q=True)
    auto = cmds.autoKeyframe(q=True, state=True)
    _character_tools()
    info = _read_target(root, definition, controls, namespace, prefix)
    name = _find_character(info)
    rig = _verify_rig(name, info) if name else None
    baking = step in ('all', 'bake')
    if rig and _hik('RetargeterIsConnected', rig):
        raise PrepError('Set the target HumanIK Source to None before running this tool.')
    keyed = _check_channels(info)
    report = dict(info=info, character=name, rig=rig, channels=0, existing_keys=len(keyed),
                  frames=None, hik_status=None)
    if step == 'check':
        if source:
            _source_check(source, info, name)
        return report
    if step in ('controls', 'bake') and not name:
        raise PrepError('Define the target skeleton first.')
    if step == 'bake' and not rig:
        raise PrepError('Assign the Custom Rig controllers first.')
    if baking:
        _source_check(source, info, name)
        if frames is None:
            frames = (cmds.playbackOptions(q=True, minTime=True), cmds.playbackOptions(q=True, maxTime=True))
        start, end = map(float, frames)
        if not all(math.isfinite(v) for v in (start, end)) or end < start:
            raise PrepError('Invalid bake range.')
        if not math.isclose(end - start, round(end - start), abs_tol=1e-6):
            raise PrepError('Use a whole number of frames for the bake interval.')
        report['frames'] = (start, end)
        if keyed and not replace_keys:
            raise PrepError('{} mapped channels already have keys. Enable Replace Keys in Range to bake.'.format(len(keyed)))
    if (step == 'skeleton' and name) or (step == 'controls' and rig):
        return report
    if name and not rig and cmds.referenceQuery(name, isNodeReferenced=True):
        raise PrepError('Set up Custom Rig mapping in the source rig file for this referenced HIK definition.')

    chunk = 'Mocap Setup - Character ' + step
    previous = _hik('hikGetCurrentCharacter') or ''
    failed = True
    cmds.undoInfo(openChunk=True, chunkName=chunk)
    try:
        cmds.autoKeyframe(state=False)
        if not name:
            name, report['hik_status'] = _create_hik(info)
            if _find_character(info) != name:
                raise PrepError('Could not verify the newly assigned skeleton.')
        _hik('hikSetCurrentCharacter', name)
        if step in ('controls', 'all') and not rig:
            rig = _assign_controls(name, info)
        if baking:
            report['channels'] = _bake_custom(name, rig, source, info, report['frames'], keyed)
        report.update(character=name, rig=rig)
        failed = False
    finally:
        try:
            cmds.currentTime(time, update=True)
            if selection:
                cmds.select(selection, replace=True, noExpand=True)
            else:
                cmds.select(clear=True)
        finally:
            cmds.autoKeyframe(state=auto)
            cmds.undoInfo(closeChunk=True)
        if failed:
            if cmds.undoInfo(q=True, undoName=True) == chunk:
                cmds.undo()
            else:
                cmds.warning('Could not verify the undo chunk. Review the scene before saving.')
            cmds.currentTime(time, update=True)
            if previous and cmds.objExists(previous):
                _hik('hikSetCurrentCharacter', previous)
    return report


def show_ui():
    """Open the Maya 2027 (PySide6) tool window."""
    global _DIALOG
    from PySide6 import QtCore, QtWidgets
    from shiboken6 import wrapInstance
    from maya import OpenMayaUI

    class MocapDialog(QtWidgets.QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName('OptiTrackMotionPrepUI')
            self.setWindowTitle('OptiTrack · Mocap Setup')
            self.setMinimumWidth(560)
            self.setWindowFlag(QtCore.Qt.WindowType.WindowContextHelpButtonHint, False)
            outer = QtWidgets.QVBoxLayout(self)
            self.tabs = QtWidgets.QTabWidget()
            outer.addWidget(self.tabs, 1)
            mocap = QtWidgets.QWidget()
            self.tabs.addTab(mocap, 'Mocap')
            layout = QtWidgets.QVBoxLayout(mocap)
            layout.setSpacing(12)
            file_row = QtWidgets.QHBoxLayout()
            self.xml = QtWidgets.QLineEdit(default_template())
            self.xml.setPlaceholderText('MOCAP_def.xml')
            browse = QtWidgets.QPushButton('Browse XML…')
            browse.clicked.connect(self.browse)
            file_row.addWidget(self.xml, 1)
            file_row.addWidget(browse)
            layout.addLayout(file_row)
            detect = QtWidgets.QPushButton('Check Selected Root')
            detect.clicked.connect(self.inspect)
            layout.addWidget(detect)
            self.identity = QtWidgets.QLabel('No character loaded')
            self.identity.setWordWrap(True)
            self.identity.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            layout.addWidget(self.identity)
            group = QtWidgets.QGroupBox('Timing')
            form = QtWidgets.QFormLayout(group)
            self.source = QtWidgets.QComboBox()
            self.source.addItems(['Current Frame', 'First Keyframe'])
            form.addRow('Source Start', self.source)
            target_row = QtWidgets.QHBoxLayout()
            self.preset = QtWidgets.QComboBox()
            self.preset.addItems(['0', '1', '1001', 'Custom'])
            self.preset.setCurrentIndex(2)
            self.target = QtWidgets.QDoubleSpinBox()
            self.target.setRange(-10000000, 10000000)
            self.target.setDecimals(3)
            self.target.setValue(1001)
            self.target.setEnabled(False)
            target_row.addWidget(self.preset)
            target_row.addWidget(self.target)
            form.addRow('Start Frame', target_row)
            self.pre_roll = QtWidgets.QDoubleSpinBox()
            self.pre_roll.setRange(0.001, 1000000)
            self.pre_roll.setDecimals(3)
            self.pre_roll.setValue(11)
            form.addRow('Pre-roll Frames', self.pre_roll)
            self.preview = QtWidgets.QLabel()
            form.addRow('Zero Pose Frame', self.preview)
            layout.addWidget(group)
            self.combined = QtWidgets.QPushButton('Prepare + Define HumanIK')
            self.combined.setMinimumHeight(38)
            self.combined.setStyleSheet('background: #356b87; color: white; font-weight: 600;')
            self.combined.clicked.connect(lambda: self.execute(True, True))
            layout.addWidget(self.combined)
            buttons = QtWidgets.QHBoxLayout()
            prep = QtWidgets.QPushButton('Prepare Animation')
            hik = QtWidgets.QPushButton('Define HumanIK')
            prep.clicked.connect(lambda: self.execute(True, False))
            hik.clicked.connect(lambda: self.execute(False, True))
            buttons.addWidget(prep)
            buttons.addWidget(hik)
            layout.addLayout(buttons)
            self.log = QtWidgets.QPlainTextEdit()
            self.log.setReadOnly(True)
            self.log.setMinimumHeight(120)
            layout.addWidget(self.log)
            self.build_character()
            self.path_fields = dict(zip(PATH_KEYS, (self.xml, self.bones_xml, self.ctrl_xml)))
            saved = load_paths()
            for key, field in self.path_fields.items():
                if key in saved:
                    field.setText(saved[key])
                field.setCursorPosition(len(field.text()))
                field.editingFinished.connect(self.remember_paths)
            self.saved_paths = self.current_paths()
            self.check_paths()
            open_hik = QtWidgets.QPushButton('Open HumanIK')
            open_hik.clicked.connect(self.open_hik)
            outer.addWidget(open_hik)
            for button in self.findChildren(QtWidgets.QPushButton):
                button.setAutoDefault(False)
            self.preset.currentIndexChanged.connect(self.set_preset)
            self.target.valueChanged.connect(self.update_preview)
            self.pre_roll.valueChanged.connect(self.update_preview)
            self.update_preview()

        def current_paths(self):
            return {key: field.text().strip() for key, field in self.path_fields.items()}

        def check_paths(self):
            for field in self.path_fields.values():
                value = field.text().strip()
                try:
                    missing = bool(value) and not Path(value).is_file()
                except (OSError, ValueError):
                    missing = True
                field.setToolTip(('File not found: ' if missing else '') + value)
                field.setStyleSheet('QLineEdit { border: 1px solid #cd9045; }' if missing else '')

        def remember_paths(self, *_):
            paths = self.current_paths()
            self.check_paths()
            if paths != self.saved_paths and save_paths(paths):
                self.saved_paths = paths

        def closeEvent(self, event):
            self.remember_paths()
            super().closeEvent(event)

        def build_character(self):
            page = QtWidgets.QWidget()
            self.tabs.addTab(page, 'Character')
            layout = QtWidgets.QVBoxLayout(page)
            layout.setSpacing(9)
            group = QtWidgets.QGroupBox('Target Rig')
            form = QtWidgets.QFormLayout(group)
            form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            self.rig_root = QtWidgets.QLineEdit()
            self.rig_root.setReadOnly(True)
            self.rig_root.setPlaceholderText('Top group containing skeleton and controls')
            pick = QtWidgets.QPushButton('Use Selection')
            pick.clicked.connect(self.pick_target)
            row = QtWidgets.QHBoxLayout()
            row.addWidget(self.rig_root, 1)
            row.addWidget(pick)
            form.addRow('Character', row)
            self.scope = QtWidgets.QComboBox()
            self.scope.addItems(['Hierarchy', 'Namespace'])
            self.scope.setToolTip('Hierarchy searches within the selected group. Namespace uses the selected node’s namespace.')
            self.prefix = QtWidgets.QLineEdit()
            self.prefix.setPlaceholderText('Optional, e.g. Hero_')
            self.prefix.setToolTip('Only fill this in if the skeleton XML omits a joint prefix.')
            row = QtWidgets.QHBoxLayout()
            row.addWidget(self.scope, 1)
            row.addWidget(QtWidgets.QLabel('Bone Prefix'))
            row.addWidget(self.prefix, 1)
            form.addRow('Search In', row)
            self.bones_xml = QtWidgets.QLineEdit()
            self.ctrl_xml = QtWidgets.QLineEdit()
            for field, label, hint in (
                    (self.bones_xml, 'Skeleton XML', 'HumanIK Definition'),
                    (self.ctrl_xml, 'Controls XML', 'HumanIK Custom Rig Mapping')):
                field.setPlaceholderText(hint + ' (required)')
                button = QtWidgets.QPushButton('Browse…')
                button.clicked.connect(lambda checked=False, f=field, h=hint: self.pick_xml(f, h))
                row = QtWidgets.QHBoxLayout()
                row.addWidget(field, 1)
                row.addWidget(button)
                form.addRow(label, row)
            layout.addWidget(group)
            group = QtWidgets.QGroupBox('Retarget && Bake')
            form = QtWidgets.QFormLayout(group)
            form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            self.mocap_source = QtWidgets.QComboBox()
            self.mocap_source.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            refresh = QtWidgets.QPushButton('Refresh')
            refresh.clicked.connect(self.refresh_sources)
            row = QtWidgets.QHBoxLayout()
            row.addWidget(self.mocap_source, 1)
            row.addWidget(refresh)
            form.addRow('Mocap Source', row)
            row = QtWidgets.QHBoxLayout()
            self.range_mode = QtWidgets.QComboBox()
            self.range_mode.addItems(['Playback', 'Mocap Range', 'Custom'])
            self.range_mode.setToolTip('Mocap Range uses the prepared motion start and end, excluding the zero pose.')
            row.addWidget(self.range_mode)
            self.first, self.last = QtWidgets.QDoubleSpinBox(), QtWidgets.QDoubleSpinBox()
            for spin, label in ((self.first, 'Start'), (self.last, 'End')):
                spin.setRange(-10000000, 10000000)
                spin.setDecimals(3)
                spin.setEnabled(False)
                row.addWidget(QtWidgets.QLabel(label))
                row.addWidget(spin, 1)
            form.addRow('Bake Range', row)
            self.replace_keys = QtWidgets.QCheckBox('Replace Keys in Range')
            self.replace_keys.setToolTip('Allow baking onto mapped channels with existing animation. Keys outside the range are kept.')
            form.addRow('', self.replace_keys)
            layout.addWidget(group)
            self.range_mode.currentIndexChanged.connect(self.update_frames)
            self.mocap_source.currentIndexChanged.connect(self.update_frames)
            self.tabs.currentChanged.connect(self.tab_changed)
            run = QtWidgets.QPushButton('Define Skeleton + Assign Controls + Bake')
            run.setMinimumHeight(38)
            run.setStyleSheet(self.combined.styleSheet())
            run.clicked.connect(lambda: self.character_action('all'))
            layout.addWidget(run)
            buttons = QtWidgets.QHBoxLayout()
            for label, step in (('Check Rig', 'check'), ('1. Define Skeleton', 'skeleton'),
                                ('2. Assign Controls', 'controls'), ('3. Bake', 'bake')):
                button = QtWidgets.QPushButton(label)
                button.clicked.connect(lambda checked=False, s=step: self.character_action(s))
                buttons.addWidget(button)
            layout.addLayout(buttons)
            self.char_log = QtWidgets.QPlainTextEdit()
            self.char_log.setReadOnly(True)
            self.char_log.setMinimumHeight(96)
            self.char_log.setPlainText('Put the target in T-pose at the current frame before defining it.\n'
                                       'Select the rig group, load both XMLs and choose a mocap source.')
            layout.addWidget(self.char_log, 1)

        def pick_xml(self, field, title):
            start = field.text() or self.bones_xml.text() or self.ctrl_xml.text()
            path, _ = QtWidgets.QFileDialog.getOpenFileName(self, title, start, 'HumanIK XML (*.xml)')
            if path:
                field.setText(path)
                self.remember_paths()

        def pick_target(self):
            selected = cmds.ls(selection=True, long=True, objectsOnly=True) or []
            if len(selected) != 1 or not cmds.objectType(selected[0], isAType='transform'):
                self.char_log.setPlainText('Select one rig group or a node in the character namespace.')
                return
            self.rig_root.setText(selected[0])
            self.rig_root.setToolTip(selected[0])
            self.rig_uuid = cmds.ls(selected[0], uuid=True)[0]
            self.replace_keys.setChecked(False)
            self.refresh_sources()
            self.char_log.setPlainText('Target: ' + selected[0] + '\nUse Check Rig to verify both XML files.')

        def tab_changed(self, index):
            if index == 1:
                self.refresh_sources()

        def refresh_sources(self, *_):
            old = self.mocap_source.currentData()
            try:
                if not cmds.pluginInfo('mayaHIK', q=True, loaded=True):
                    _load_hik()
                names = sorted(n for n in (cmds.ls(type='HIKCharacterNode') or [])
                               if cmds.getAttr(n + '.InputCharacterizationLock'))
                self.mocap_source.blockSignals(True)
                self.mocap_source.clear()
                self.mocap_source.addItem('Select a locked HumanIK character…', None)
                for name in names:
                    self.mocap_source.addItem(name, name)
                if old in names:
                    self.mocap_source.setCurrentIndex(names.index(old) + 1)
                elif len(names) == 1 and old is None:
                    self.mocap_source.setCurrentIndex(1)
            except Exception as exc:
                self.char_log.setPlainText(str(exc))
            finally:
                self.mocap_source.blockSignals(False)
                self.update_frames()

        def read_frames(self):
            mode = self.range_mode.currentIndex()
            if mode == 2:
                return self.first.value(), self.last.value()
            if mode == 0:
                return cmds.playbackOptions(q=True, minTime=True), cmds.playbackOptions(q=True, maxTime=True)
            source = self.mocap_source.currentData()
            if source and cmds.objExists(source):
                hips = cmds.listConnections(source + '.Hips', s=True, d=False) or []
                node = _unique_path(hips[0]) if hips else ''
                while node:
                    meta = _metadata(node)
                    if meta and 'start' in meta and 'end' in meta:
                        if meta.get('time_unit') != cmds.currentUnit(q=True, time=True):
                            raise PrepError('Scene and mocap frame rates differ. Check the imported motion.')
                        return meta['start'], meta['end']
                    node = node.rpartition('|')[0]
            raise PrepError('No prepared range on this source. Choose Playback or Custom.')

        def update_frames(self, *_):
            custom = self.range_mode.currentIndex() == 2
            for spin in (self.first, self.last):
                spin.setEnabled(custom)
                spin.setSpecialValueText('')
            if not custom:
                try:
                    start, end = self.read_frames()
                    self.first.setValue(start)
                    self.last.setValue(end)
                except Exception as exc:
                    for spin in (self.first, self.last):
                        spin.setSpecialValueText('—')
                        spin.setValue(spin.minimum())
                    self.char_log.setPlainText(str(exc))
            elif self.first.value() == self.first.minimum():
                self.first.setValue(cmds.playbackOptions(q=True, minTime=True))
                self.last.setValue(cmds.playbackOptions(q=True, maxTime=True))

        def character_action(self, step):
            try:
                self.remember_paths()
                root = self.rig_root.text()
                if not root or (cmds.ls(root, uuid=True) or []) != [self.rig_uuid]:
                    raise PrepError('Select the target rig in this scene and click Use Selection.')
                baking = step in ('all', 'bake')
                source = self.mocap_source.currentData()
                if baking:
                    self.update_frames()
                result = run_character(root, self.bones_xml.text().strip(), self.ctrl_xml.text().strip(),
                                       source if baking else None, step, self.scope.currentIndex() == 1,
                                       self.prefix.text().strip(), self.read_frames() if baking else None,
                                       self.replace_keys.isChecked())
                info = result['info']
                mapped = info['expected']
                count = len({v[0] for v in mapped.values()})
                rows = ['Bones: {}  |  Controllers: {}  |  Mappings: {}'.format(len(info['mapping']), count, len(mapped)),
                        'HumanIK: {}  |  Custom Rig: {}'.format(result['character'] or 'Not defined',
                                                               result['rig'] or 'Not assigned')]
                if result['hik_status'] in (2, 4):
                    rows.append('Pose warnings: check yellow markers in HumanIK Definition.')
                if step == 'check':
                    rows.insert(0, 'Both XML files match the target. {} channels already keyed.'.format(result['existing_keys']))
                    rows.extend('{} → {}'.format(k, _leaf(v)) for k, v in info['mapping'].items())
                    rows.extend('{} {} → {}'.format(k[0], k[1], _leaf(v[0])) for k, v in mapped.items())
                elif baking:
                    rows.insert(0, 'Baked {} channels from {}  |  {:g}–{:g}'.format(
                        result['channels'], source, *result['frames']))
                    self.replace_keys.setChecked(False)
                else:
                    rows.insert(0, 'Skeleton verified and locked.' if step == 'skeleton' else 'Custom Rig assigned and verified.')
                self.char_log.setPlainText('\n'.join(rows))
            except Exception as exc:
                self.char_log.setPlainText('Failed: ' + str(exc))
                cmds.warning(str(exc))
                if not isinstance(exc, PrepError):
                    traceback.print_exc()

        def browse(self):
            self.pick_xml(self.xml, 'Mocap Definition')

        def set_preset(self, index):
            self.target.setEnabled(index == 3)
            if index < 3:
                self.target.setValue([0, 1, 1001][index])
            self.update_preview()

        def update_preview(self, *_):
            start = self.target.value()
            self.preview.setText('{:g}'.format(start - self.pre_roll.value()))

        def inspect(self):
            try:
                self.remember_paths()
                info = inspect_selection(self.xml.text().strip())
                self.identity.setText('Prefix: {}{}\nRoot: {}'.format(info['namespace'], info['prefix'] or '(none)', info['root']))
                rows = ['Ready: {} nodes, {} HumanIK slots.'.format(len(info['nodes']), len(info['mapping'])),
                        'Range: {} | Rate: {}'.format(info['key_range'], cmds.currentUnit(q=True, time=True)),
                        'Character: ' + info['character_name']]
                rows.extend('{} → {}'.format(slot, _leaf(node)) for slot, node in info['mapping'].items())
                self.log.setPlainText('\n'.join(rows))
            except Exception as exc:
                self.log.setPlainText(str(exc))

        def execute(self, prepare, characterize):
            try:
                self.remember_paths()
                result = run_setup(self.xml.text().strip(), self.target.value(), self.pre_roll.value(),
                                   'current' if self.source.currentIndex() == 0 else 'first', prepare, characterize)
                self.identity.setText('Root: ' + result['info']['root'])
                rows = ['Complete.']
                if result['motion']:
                    m = result['motion']
                    rows.append('Range: {start:g}–{end:g} | Zero pose: {pose:g}'.format(**m))
                if result['character']:
                    rows.append('HumanIK: {} (locked)'.format(result['character']))
                    if result['hik_status'] in (2, 4):
                        rows.append('Pose warnings: check yellow markers in HumanIK Definition.')
                self.log.setPlainText('\n'.join(rows))
            except Exception as exc:
                self.log.setPlainText('Failed: ' + str(exc))
                cmds.warning(str(exc))
                if not isinstance(exc, PrepError):
                    traceback.print_exc()

        def open_hik(self):
            try:
                _load_hik()
                mel.eval('HIKCharacterControlsTool;')
            except Exception as exc:
                (self.char_log if self.tabs.currentIndex() else self.log).setPlainText(str(exc))

    if _DIALOG is not None:
        try:
            _DIALOG.close()
            _DIALOG.deleteLater()
        except RuntimeError:
            pass
    pointer = OpenMayaUI.MQtUtil.mainWindow()
    parent = wrapInstance(int(pointer), QtWidgets.QWidget) if pointer else None
    _DIALOG = MocapDialog(parent)
    _DIALOG.show()
    return _DIALOG


def onMayaDroppedPythonFile(*_):
    show_ui()


if __name__ == '__main__':
    show_ui()
