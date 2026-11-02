import pytest
from onshape_native.viewer_mesh import face_triangles, obj_bytes
from onshape_native.client import OnshapeError


def face(indices=None):
    return {'primitive':'triangle_strip','positions':[0.,0.,0.,1.,0.,0.,0.,1.,0.,1.,1.,0.], 'indices':indices or [0,1,2,3]}


def test_source_strip_winding_and_restart():
    assert face_triangles(face()) == [(2,1,0),(3,1,2)]
    assert face_triangles(face([0,1,2,2,3,3,0,1])) == [(2,1,0),(1,0,3)]


def test_obj_preserves_distinct_bodies_coordinates_and_units():
    f=face();f['positions'][0]=0.12345678901234567
    data={'bodies':[{'faces':[f]},{'faces':[face()]}]}
    raw,stats=obj_bytes(data)
    assert b'o body_0' in raw and b'o body_1' in raw
    assert b'0.12345678901234566' in raw
    assert b'f 7 6 5' in raw
    assert stats['vertices']==8 and stats['triangles']==4


@pytest.mark.parametrize('bad', [dict(face(),indices=[0,1,99]),dict(face(),positions=[float('nan'),0,0]),dict(face(),primitive='unknown')])
def test_invalid_geometry_rejected(bad):
    with pytest.raises(OnshapeError):obj_bytes({'bodies':[{'faces':[bad]}]})
