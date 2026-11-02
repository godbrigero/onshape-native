"""Save individual loaded viewer parts without invoking server export/translation."""
import math
from .client import OnshapeError


def face_triangles(face):
    points, indices = face.get('positions'), face.get('indices')
    if (not isinstance(points, list) or not points or len(points) % 3 or
            any(type(x) not in (int, float) or not math.isfinite(x) for x in points)):
        raise OnshapeError('Invalid viewer vertex buffer.')
    if (not isinstance(indices, list) or not indices or
            any(type(i) is not int or not 0 <= i < len(points)//3 for i in indices)):
        raise OnshapeError('Invalid viewer index buffer.')
    if face.get('primitive') == 'triangles':
        if len(indices) % 3:
            raise OnshapeError('Incomplete triangle buffer.')
        triangles = [tuple(indices[i:i+3]) for i in range(0, len(indices), 3)]
    elif face.get('primitive') == 'triangle_strip':
        # Match the viewer's source-verified strip converter, including winding
        # reset after degenerate connectors. No welding, rounding or repair.
        triangles, restart, parity = [], True, 0
        for a, b, c in zip(indices, indices[1:], indices[2:]):
            if c != b and b != a:
                if restart:
                    restart, parity = False, 0
                triangles.append((c, b, a) if parity % 2 == 0 else (c, a, b))
                parity += 1
            else:
                restart = True
    else:
        raise OnshapeError('Unsupported viewer primitive.')
    return triangles


def obj_bytes(data):
    bodies = data.get('bodies')
    if not isinstance(bodies, list) or not bodies:
        raise OnshapeError('Viewer returned no body geometry.')
    lines = ['# Onshape loaded display tessellation; not exact CAD', '# units: meter; coordinates: part-local']
    offset, triangle_count = 0, 0
    lower, upper = [math.inf]*3, [-math.inf]*3
    for number, body in enumerate(bodies):
        if not body.get('faces'):
            raise OnshapeError('Body has no faces; refusing partial file.')
        # Numeric OBJ names avoid injecting model text as file directives.
        lines.append(f'o body_{number}')
        for face_number, face in enumerate(body['faces']):
            triangles = face_triangles(face)
            lines.append(f'g body_{number}_face_{face_number}')
            points = face['positions']
            for i in range(0, len(points), 3):
                xyz = points[i:i+3]
                lines.append('v ' + ' '.join(format(v, '.17g') for v in xyz))
                for axis, value in enumerate(xyz):
                    lower[axis] = min(lower[axis], value)
                    upper[axis] = max(upper[axis], value)
            for triangle in triangles:
                lines.append('f ' + ' '.join(str(i+offset+1) for i in triangle))
            offset += len(points)//3
            triangle_count += len(triangles)
    if not triangle_count:
        raise OnshapeError('No triangles; refusing empty file.')
    return ('\n'.join(lines)+'\n').encode(), {'body_count':len(bodies), 'vertices':offset,
        'triangles':triangle_count, 'bounds_m':{'min':lower, 'max':upper}}


async def run(service, url, action, tab_id, snapshot, part_index):
    target, configuration = service.target(url)
    if target['wvm'] != 'w' or configuration:
        raise OnshapeError('Use an unconfigured workspace viewer URL.')
    native = {'did':target['did'], 'wid':target['wvmid'], 'eid':target['eid']}
    args = {'action':'list'}
    if action == 'download':
        saved = service.store.read(snapshot)
        if saved.get('kind') != 'viewer-mesh-list' or saved.get('url') != url:
            raise OnshapeError('Use the viewer mesh list snapshot for this exact URL.')
        if tab_id is not None and saved['tab_id'] != tab_id:
            raise OnshapeError('Viewer snapshot belongs to another browser tab.')
        tab_id = saved['tab_id']
        if type(part_index) is not int or not 0 <= part_index < len(saved['parts']):
            raise OnshapeError('Choose a part_index from the list snapshot.')
        part = saved['parts'][part_index]
        args = {'action':'read', 'expected_microversion':saved['microversion'],
                **{k:part[k] for k in ('body_id','full_element_id','occurrence_path')}}
    result = await service.client.command({'kind':'viewer_mesh', 'target':native, 'tab_id':tab_id, 'args':args})
    if action == 'list':
        result.update(kind='viewer-mesh-list', url=url)
        for i, part in enumerate(result['parts']):
            part['part_index'] = i
        artifact = service.store.put(result)['artifact']
        return {'snapshot':artifact, **service.store.page(result['parts']), 'microversion':result['microversion'],
                'tab_id':result['tab_id'], 'exact_cad':False}
    if (result.get('microversion') != args['expected_microversion'] or
            any(result.get('part', {}).get(k) != args[k] for k in ('body_id','full_element_id','occurrence_path'))):
        raise OnshapeError('Viewer returned a different revision or part; no file saved.')
    raw, statistics = obj_bytes(result)
    output = service.store.put(raw, 'obj')
    provenance = service.store.put({**result, 'statistics':statistics, 'mesh_artifact':output['artifact']})
    return {**output, **statistics, 'download_path':'/artifacts/' + output['artifact'],
            'provenance':provenance['artifact'], 'exact_cad':False,
            'units':'meter', 'coordinate_frame':'part-local', 'occurrence_transform':result['occurrence_transform'],
            'quality':result['quality'], 'closed_solid_verified':False}
