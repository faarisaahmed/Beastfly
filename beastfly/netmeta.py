"""Reading .NET assemblies without .NET.

A mod's DLLs list the assemblies and types they were built against, which is
how Beastfly tells a Silksong mod from one for another game. Other managers
read these with Mono.Cecil. Beastfly is standard-library Python, so this is a
small ECMA-335 reader: just enough of the PE format and the metadata tables
to answer that, and nothing that executes or trusts what it reads. Any
malformed input makes it return None. Shared with Vengefly.
"""

import struct

# ------------------------------------------------------------ PE layout

_DIR_RESOURCE = 2
_DIR_CLI = 14


class FormatError(Exception):
    pass


class _PE:
    def __init__(self, data):
        self.data = data
        if len(data) < 0x40 or data[:2] != b"MZ":
            raise FormatError("not a PE file")
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            raise FormatError("no PE signature")
        coff = pe + 4
        sections, = struct.unpack_from("<H", data, coff + 2)
        optional_size, = struct.unpack_from("<H", data, coff + 16)
        optional = coff + 20
        magic, = struct.unpack_from("<H", data, optional)
        if magic == 0x10B:
            count_at, dirs_at = optional + 92, optional + 96
        elif magic == 0x20B:
            count_at, dirs_at = optional + 108, optional + 112
        else:
            raise FormatError("unknown optional header")
        count, = struct.unpack_from("<I", data, count_at)
        self.dirs = []
        for index in range(min(count, 16)):
            self.dirs.append(struct.unpack_from("<II", data, dirs_at + index * 8))
        self.sections = []
        table = optional + optional_size
        for index in range(sections):
            base = table + index * 40
            vsize, vaddr, rsize, raw = struct.unpack_from("<IIII", data, base + 8)
            self.sections.append((vaddr, max(vsize, rsize), raw))

    def offset(self, rva):
        for vaddr, size, raw in self.sections:
            if vaddr <= rva < vaddr + size:
                return raw + (rva - vaddr)
        raise FormatError("rva outside every section")

    def directory(self, index):
        if index >= len(self.dirs):
            return None
        rva, size = self.dirs[index]
        if not rva or not size:
            return None
        return self.offset(rva), size


# ------------------------------------------------------ metadata schema
#
# Column kinds: an int is a fixed width in bytes; "S", "G", "B" index the
# string, guid and blob heaps; ("T", n) indexes table n; ("C", name) is a
# coded index over several tables.

_CODED = {
    "TypeDefOrRef": (2, (0x02, 0x01, 0x1B)),
    "HasConstant": (2, (0x04, 0x08, 0x17)),
    "HasCustomAttribute": (5, (0x06, 0x04, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x00, 0x0E,
                               0x17, 0x14, 0x11, 0x1A, 0x1B, 0x20, 0x23, 0x26, 0x27,
                               0x28, 0x2A, 0x2C, 0x2B)),
    "HasFieldMarshal": (1, (0x04, 0x08)),
    "HasDeclSecurity": (2, (0x02, 0x06, 0x20)),
    "MemberRefParent": (3, (0x02, 0x01, 0x1A, 0x06, 0x1B)),
    "HasSemantics": (1, (0x14, 0x17)),
    "MethodDefOrRef": (1, (0x06, 0x0A)),
    "MemberForwarded": (1, (0x04, 0x06)),
    "Implementation": (2, (0x26, 0x23, 0x27)),
    "CustomAttributeType": (3, (0x06, 0x0A)),
    "ResolutionScope": (2, (0x00, 0x1A, 0x23, 0x01)),
    "TypeOrMethodDef": (1, (0x02, 0x06)),
}

_TABLES = {
    0x00: (2, "S", "G", "G", "G"),                                   # Module
    0x01: (("C", "ResolutionScope"), "S", "S"),                       # TypeRef
    0x02: (4, "S", "S", ("C", "TypeDefOrRef"), ("T", 0x04), ("T", 0x06)),  # TypeDef
    0x03: (("T", 0x04),),                                            # FieldPtr
    0x04: (2, "S", "B"),                                             # Field
    0x05: (("T", 0x06),),                                            # MethodPtr
    0x06: (4, 2, 2, "S", "B", ("T", 0x08)),                          # MethodDef
    0x07: (("T", 0x08),),                                            # ParamPtr
    0x08: (2, 2, "S"),                                               # Param
    0x09: (("T", 0x02), ("C", "TypeDefOrRef")),                      # InterfaceImpl
    0x0A: (("C", "MemberRefParent"), "S", "B"),                      # MemberRef
    0x0B: (2, ("C", "HasConstant"), "B"),                            # Constant
    0x0C: (("C", "HasCustomAttribute"), ("C", "CustomAttributeType"), "B"),
    0x0D: (("C", "HasFieldMarshal"), "B"),                           # FieldMarshal
    0x0E: (2, ("C", "HasDeclSecurity"), "B"),                        # DeclSecurity
    0x0F: (2, 4, ("T", 0x02)),                                       # ClassLayout
    0x10: (4, ("T", 0x04)),                                          # FieldLayout
    0x11: ("B",),                                                    # StandAloneSig
    0x12: (("T", 0x02), ("T", 0x14)),                                # EventMap
    0x13: (("T", 0x14),),                                            # EventPtr
    0x14: (2, "S", ("C", "TypeDefOrRef")),                           # Event
    0x15: (("T", 0x02), ("T", 0x17)),                                # PropertyMap
    0x16: (("T", 0x17),),                                            # PropertyPtr
    0x17: (2, "S", "B"),                                             # Property
    0x18: (2, ("T", 0x06), ("C", "HasSemantics")),                   # MethodSemantics
    0x19: (("T", 0x02), ("C", "MethodDefOrRef"), ("C", "MethodDefOrRef")),
    0x1A: ("S",),                                                    # ModuleRef
    0x1B: ("B",),                                                    # TypeSpec
    0x1C: (2, ("C", "MemberForwarded"), "S", ("T", 0x1A)),           # ImplMap
    0x1D: (4, ("T", 0x04)),                                          # FieldRVA
    0x1E: (4, 4),                                                    # EncLog
    0x1F: (4,),                                                      # EncMap
    0x20: (4, 2, 2, 2, 2, 4, "B", "S", "S"),                         # Assembly
    0x21: (4,),                                                      # AssemblyProcessor
    0x22: (4, 4, 4),                                                 # AssemblyOS
    0x23: (2, 2, 2, 2, 4, "B", "S", "S", "B"),                       # AssemblyRef
    0x24: (4, ("T", 0x23)),                                          # AssemblyRefProcessor
    0x25: (4, 4, 4, ("T", 0x23)),                                    # AssemblyRefOS
    0x26: (4, "S", "B"),                                             # File
    0x27: (4, 4, "S", "S", ("C", "Implementation")),                 # ExportedType
    0x28: (4, 4, "S", ("C", "Implementation")),                      # ManifestResource
    0x29: (("T", 0x02), ("T", 0x02)),                                # NestedClass
    0x2A: (2, 2, ("C", "TypeOrMethodDef"), "S"),                     # GenericParam
    0x2B: (("C", "MethodDefOrRef"), "B"),                            # MethodSpec
    0x2C: (("T", 0x2A), ("C", "TypeDefOrRef")),                      # GenericParamConstraint
}

ELEMENT_I4 = 0x08
ELEMENT_STRING = 0x0E


class Assembly:
    """The parts of a .NET assembly's metadata Beastfly cares about."""

    def __init__(self, data):
        self.data = data
        pe = _PE(data)
        cli = pe.directory(_DIR_CLI)
        if cli is None:
            raise FormatError("not a .NET assembly")
        meta_rva, meta_size = struct.unpack_from("<II", data, cli[0] + 8)
        root = pe.offset(meta_rva)
        if struct.unpack_from("<I", data, root)[0] != 0x424A5342:
            raise FormatError("bad metadata signature")
        length, = struct.unpack_from("<I", data, root + 12)
        cursor = root + 16 + length
        count, = struct.unpack_from("<H", data, cursor + 2)
        cursor += 4
        self.streams = {}
        for _ in range(count):
            offset, size = struct.unpack_from("<II", data, cursor)
            cursor += 8
            end = data.index(b"\0", cursor)
            name = data[cursor:end].decode("ascii", "replace")
            cursor = (end + 4) & ~3
            self.streams[name] = (root + offset, size)
        tables = self.streams.get("#~") or self.streams.get("#-")
        if tables is None:
            raise FormatError("no metadata tables")
        self._read_tables(tables[0])
        self._pe = pe

    # ------------------------------------------------------- heaps

    def _read_tables(self, base):
        data = self.data
        heap_sizes = data[base + 6]
        valid, = struct.unpack_from("<Q", data, base + 8)
        cursor = base + 24
        self.rows = {}
        for table in range(64):
            if valid >> table & 1:
                self.rows[table], = struct.unpack_from("<I", data, cursor)
                cursor += 4
        if heap_sizes & 0x40:
            cursor += 4                         # extra data in uncompressed #- streams
        self._string_size = 4 if heap_sizes & 1 else 2
        self._guid_size = 4 if heap_sizes & 2 else 2
        self._blob_size = 4 if heap_sizes & 4 else 2

        self.layout = {}
        for table in sorted(self.rows):
            if table not in _TABLES:
                raise FormatError("unknown metadata table 0x%02x" % table)
            columns = [self._width(kind) for kind in _TABLES[table]]
            row = sum(columns)
            self.layout[table] = (cursor, row, columns)
            cursor += row * self.rows[table]

    def _width(self, kind):
        if isinstance(kind, int):
            return kind
        if kind == "S":
            return self._string_size
        if kind == "G":
            return self._guid_size
        if kind == "B":
            return self._blob_size
        if kind[0] == "T":
            return 2 if self.rows.get(kind[1], 0) < 0x10000 else 4
        bits, tables = _CODED[kind[1]]
        largest = max(self.rows.get(t, 0) for t in tables)
        return 2 if largest < (1 << (16 - bits)) else 4

    def row(self, table, index):
        """Row `index` (1-based) of `table`, as a tuple of integers."""
        start, size, columns = self.layout[table]
        cursor = start + (index - 1) * size
        out = []
        for width in columns:
            out.append(int.from_bytes(self.data[cursor:cursor + width], "little"))
            cursor += width
        return tuple(out)

    def count(self, table):
        return self.rows.get(table, 0)

    def string(self, offset):
        start, size = self.streams.get("#Strings", (0, 0))
        position = start + offset
        end = self.data.index(b"\0", position)
        return self.data[position:end].decode("utf-8", "replace")

    def blob(self, offset):
        start, _ = self.streams.get("#Blob", (0, 0))
        position = start + offset
        first = self.data[position]
        if first & 0x80 == 0:
            length, position = first, position + 1
        elif first & 0xC0 == 0x80:
            length = ((first & 0x3F) << 8) | self.data[position + 1]
            position += 2
        else:
            length = (((first & 0x1F) << 24) | (self.data[position + 1] << 16)
                      | (self.data[position + 2] << 8) | self.data[position + 3])
            position += 4
        return self.data[position:position + length]

    # ------------------------------------------------------- queries

    @property
    def name(self):
        if not self.count(0x20):
            return ""
        return self.string(self.row(0x20, 1)[7])

    @property
    def version(self):
        """The AssemblyVersion, as '1.2.3.4'."""
        if not self.count(0x20):
            return ""
        _, major, minor, build, revision = self.row(0x20, 1)[:5]
        return "%d.%d.%d.%d" % (major, minor, build, revision)

    def references(self):
        """[(name, version)] of every assembly this one links against."""
        out = []
        for index in range(1, self.count(0x23) + 1):
            major, minor, build, revision, _, _, name, _, _ = self.row(0x23, index)
            out.append((self.string(name), "%d.%d.%d.%d" % (major, minor, build, revision)))
        return out

    def type_references(self):
        """{(assembly, namespace, name)} of every outside type used here.

        Nested types are left out: their scope is the type around them, which
        is listed in its own right.
        """
        out = set()
        for index in range(1, self.count(0x01) + 1):
            scope, name, namespace = self.row(0x01, index)
            if scope & 3 != 2 or not scope >> 2:         # 2: an AssemblyRef
                continue
            assembly = self.string(self.row(0x23, scope >> 2)[6])
            out.add((assembly, self.string(namespace), self.string(name)))
        return out

    def find_type(self, namespace, name):
        """1-based TypeDef index of namespace.name, or None."""
        for index in range(1, self.count(0x02) + 1):
            row = self.row(0x02, index)
            if self.string(row[1]) == name and self.string(row[2]) == namespace:
                return index
        return None

    def types(self):
        """(namespace, name) of every type defined here."""
        out = []
        for index in range(1, self.count(0x02) + 1):
            row = self.row(0x02, index)
            out.append((self.string(row[2]), self.string(row[1])))
        return out

    def _fields(self, type_index):
        first = self.row(0x02, type_index)[4]
        if type_index < self.count(0x02):
            last = self.row(0x02, type_index + 1)[4]
        else:
            last = self.count(0x04) + 1
        indirect = self.count(0x03)
        for position in range(first, last):
            yield self.row(0x03, position)[0] if indirect else position

    def constant(self, namespace, type_name, field_name):
        """The literal value of a const field, or None if there isn't one."""
        type_index = self.find_type(namespace, type_name)
        if type_index is None:
            return None
        target = None
        for field in self._fields(type_index):
            if self.string(self.row(0x04, field)[1]) == field_name:
                target = field
                break
        if target is None:
            return None
        for index in range(1, self.count(0x0B) + 1):
            kind, parent, value = self.row(0x0B, index)
            if parent & 3 == 0 and parent >> 2 == target:
                raw = self.blob(value)
                element = kind & 0xFF
                if element == ELEMENT_STRING:
                    return raw.decode("utf-16-le", "replace")
                if element == ELEMENT_I4 and len(raw) >= 4:
                    return struct.unpack("<i", raw[:4])[0]
                return raw
        return None

    def file_version(self):
        return file_version(self.data)


def load(path):
    """Assembly for the DLL at `path`, or None if it can't be read as one."""
    try:
        with open(str(path), "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    return parse(data)


def parse(data):
    try:
        return Assembly(data)
    except (FormatError, struct.error, IndexError, ValueError, KeyError):
        return None


# ------------------------------------------------------------ versions

def file_version(data):
    """FileVersion from the Win32 version resource, as '1.2.3.4', or ''.

    Found by its VS_FIXEDFILEINFO signature rather than by walking the
    resource tree: the signature is unambiguous and this needs no section
    arithmetic.
    """
    marker = data.find(b"\xbd\x04\xef\xfe")
    if marker < 0 or marker + 16 > len(data):
        return ""
    high, low = struct.unpack_from("<II", data, marker + 8)
    return "%d.%d.%d.%d" % (high >> 16, high & 0xFFFF, low >> 16, low & 0xFFFF)
