"""Brand the stock, unsigned x64 distlib Windows launcher in place.
Only its numeric icon resources and optional-header checksum are changed.
"""
import struct

def embed_icon(stub: bytes, icon: bytes) -> bytes:
    data = bytearray(stub)
    def at(fmt, pos):
        return struct.unpack_from("<"+fmt, data, pos)
    pe = at("I", 0x3c)[0]
    assert data[pe:pe+4] == b"PE\0\0"
    machine, count = at("HH", pe+4)
    opt = pe+24
    assert machine == 0x8664 and at("H", opt)[0] == 0x20b
    assert at("II", opt+112+4*8) == (0,0), "Do not modify a signed launcher"
    table = opt+at("H",pe+20)[0]
    sections = [table+40*i for i in range(count)]
    sec = next(p for p in sections if data[p:p+8].rstrip(b"\0")==b".rsrc")
    _, rva, raw_size, raw = at("IIII", sec+8)
    assert at("I",opt+112+2*8)[0] == rva

    def children(off):
        named, ids = at("HH", raw+off+12)
        assert named == 0, "Unexpected named resource"
        return dict(at("II",raw+off+16+8*i) for i in range(ids))

    def path(kind):
        addr = children(0)[kind]
        assert addr & 0x80000000
        result={}
        for ident, ptr in children(addr & 0x7fffffff).items():
            assert ptr & 0x80000000
            leaves=children(ptr & 0x7fffffff)
            assert len(leaves)==1
            leaf=next(iter(leaves.values()))
            location,size,_,_=at("IIII",raw+leaf)
            base=location-rva
            assert 0 <= base < raw_size and base+size<=raw_size
            result[ident]=(leaf,base,size)
        return result

    old_icons=path(3)
    group,=path(14).values()
    leaf_g,offset_g,size_g=group
    pos=min(base for leaf,base,size in old_icons.values())
    end=offset_g
    for leaf,old,n in old_icons.values():
        assert pos<=old<end and old+n<=end
    for kind in [16,24]:
        for _,base,n in path(kind).values():
            assert not (pos<base+n and base<end), "Would overlap another resource"

    reserved,kind,n=struct.unpack_from("<HHH",icon)
    assert (reserved,kind)==(0,1) and n == len(old_icons)
    assert size_g >= 6+14*n
    records=[]
    for i, ident in enumerate(sorted(old_icons)):
        w,h,color,res,planes,bits,size,ico_pos=struct.unpack_from("<BBBBHHII",icon,6+16*i)
        blob=icon[ico_pos:ico_pos+size]
        assert len(blob)==size and pos+size<=end, "New icon does not fit resource area"
        leaf,_,_=old_icons[ident]
        struct.pack_into("<II",data,raw+leaf,rva+pos,size)
        data[raw+pos:raw+pos+size]=blob
        records.append(struct.pack("<BBBBHHIH",w,h,color,res,planes,bits,size,ident))
        pos=(pos+size+3)&~3
    assert pos<=end
    data[raw+pos:raw+end]=b"\0"*(end-pos)
    new_group=struct.pack("<HHH",0,1,n)+b"".join(records)
    data[raw+offset_g:raw+offset_g+len(new_group)] = new_group
    struct.pack_into("<I",data,opt+64,0)  # Windows GUI applications do not require a PE checksum
    return bytes(data)
