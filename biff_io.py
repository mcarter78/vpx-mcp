"""
BIFF reader/writer for VPX files.
Adapted from vpx-lightmapper by Vincent Bousquet (GPL v3).
"""
import struct
import io


class BIFF_reader:
    def __init__(self, data):
        if isinstance(data, (bytes, bytearray)):
            self.data = data
        else:
            self.data = data
        self.pos = 0
        self.bytes_in_record_remaining = 0
        self.tag = None

    def get_u8(self):
        v = self.data[self.pos]
        self.pos += 1
        self.bytes_in_record_remaining -= 1
        return v

    def get_u16(self):
        v = struct.unpack_from('<H', self.data, self.pos)[0]
        self.pos += 2
        self.bytes_in_record_remaining -= 2
        return v

    def get_u32(self):
        v = struct.unpack_from('<I', self.data, self.pos)[0]
        self.pos += 4
        self.bytes_in_record_remaining -= 4
        return v

    def get_float(self):
        v = struct.unpack_from('<f', self.data, self.pos)[0]
        self.pos += 4
        self.bytes_in_record_remaining -= 4
        return v

    def get_str(self, count):
        v = self.data[self.pos:self.pos + count].decode('latin_1')
        self.pos += count
        self.bytes_in_record_remaining -= count
        return v

    def get_string(self):
        count = self.get_u32()
        v = self.data[self.pos:self.pos + count].decode('latin_1')
        self.pos += count
        self.bytes_in_record_remaining -= count
        return v

    def get_wide_string(self):
        count = self.get_u32()
        v = self.data[self.pos:self.pos + count].decode('utf-16-le')
        self.pos += count
        self.bytes_in_record_remaining -= count
        return v

    def get_bool(self):
        v = struct.unpack_from('<I', self.data, self.pos)[0]
        self.pos += 4
        self.bytes_in_record_remaining -= 4
        return v != 0

    def get_color(self, has_alpha=False):
        if has_alpha:
            r = self.get_u8()
            g = self.get_u8()
            b = self.get_u8()
            a = self.get_u8()
            return (r, g, b, a)
        else:
            r = self.get_u8()
            g = self.get_u8()
            b = self.get_u8()
            _ = self.get_u8()  # pad
            return (r, g, b)

    def next(self, warn=True):
        self.skip_tag()
        if self.pos >= len(self.data):
            self.tag = 'ENDB'
            self.bytes_in_record_remaining = 0
            return
        size = struct.unpack_from('<I', self.data, self.pos)[0]
        self.pos += 4
        self.bytes_in_record_remaining = size - 4
        self.tag = self.data[self.pos:self.pos + 4].decode('latin_1')
        self.pos += 4
        self.bytes_in_record_remaining -= 0  # tag bytes already consumed from size

    def skip_tag(self):
        if self.bytes_in_record_remaining > 0:
            self.pos += self.bytes_in_record_remaining
            self.bytes_in_record_remaining = 0

    def is_eof(self):
        return self.tag == 'ENDB' or self.pos >= len(self.data)

    def delete_tag(self):
        self.bytes_in_record_remaining = 0


class BIFF_writer:
    def __init__(self):
        self.data = io.BytesIO()
        self.tag_start = None
        self.record_size = 0

    def new_tag(self, tag):
        self.tag_start = self.data.tell()
        self.data.write(b'\x00\x00\x00\x00')  # size placeholder
        if isinstance(tag, str):
            self.data.write(tag.encode('latin_1'))
        else:
            self.data.write(tag)
        self.record_size = 4  # 4 bytes for the tag itself

    def end_tag(self):
        end = self.data.tell()
        self.data.seek(self.tag_start)
        self.data.write(struct.pack('<I', self.record_size))
        self.data.seek(end)

    def write_u8(self, value):
        self.data.write(struct.pack('<B', value))
        self.record_size += 1

    def write_u16(self, value):
        self.data.write(struct.pack('<H', value))
        self.record_size += 2

    def write_u32(self, value):
        self.data.write(struct.pack('<I', value))
        self.record_size += 4

    def write_float(self, value):
        self.data.write(struct.pack('<f', value))
        self.record_size += 4

    def write_bool(self, value):
        self.write_u32(0xFFFFFFFF if value else 0x00000000)

    def write_string(self, value):
        encoded = value.encode('latin_1')
        self.write_u32(len(encoded))
        self.data.write(encoded)
        self.record_size += len(encoded)

    def write_wide_string(self, value):
        encoded = value.encode('utf-16-le')
        self.write_u32(len(encoded))
        self.data.write(encoded)
        self.record_size += len(encoded)

    def write_color(self, r, g, b, a=0):
        self.write_u8(r)
        self.write_u8(g)
        self.write_u8(b)
        self.write_u8(a)

    def write_data(self, data):
        self.data.write(data)
        self.record_size += len(data)

    def write_tagged_u32(self, tag, value):
        self.new_tag(tag)
        self.write_u32(value)
        self.end_tag()

    def write_tagged_float(self, tag, value):
        self.new_tag(tag)
        self.write_float(value)
        self.end_tag()

    def write_tagged_bool(self, tag, value):
        self.new_tag(tag)
        self.write_bool(value)
        self.end_tag()

    def write_tagged_string(self, tag, value):
        self.new_tag(tag)
        self.write_string(value)
        self.end_tag()

    def write_tagged_wide_string(self, tag, value):
        self.new_tag(tag)
        self.write_wide_string(value)
        self.end_tag()

    def write_tagged_data(self, tag, data):
        self.new_tag(tag)
        self.write_data(data)
        self.end_tag()

    def close(self):
        self.new_tag('ENDB')
        self.end_tag()
        return self.data.getvalue()
