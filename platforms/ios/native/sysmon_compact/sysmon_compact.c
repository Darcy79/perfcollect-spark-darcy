/* Bounded NSKeyedArchive projection. Unsupported inputs use the SDK decoder. */
#include <stddef.h>
#include <stdint.h>

#define EXPORT __declspec(dllexport)
#define MAX_BYTES (4u << 20)
#define MAX_NODES 200000u
#define MAX_DEPTH 32u
#define MAX_OUTPUT 16384u
#define MAX_PIDS 18u

enum { P_SIMPLE=0, P_INTEGER=1, P_REAL=2, P_DATA=4, P_ASCII=5, P_UTF16=6,
       P_UID=8, P_ARRAY=10, P_DICT=13 };
enum { V_NULL, V_BOOL, V_INT, V_NEG, V_REAL32, V_REAL64, V_DATA, V_ASCII,
       V_UTF16, V_LIST, V_MUTABLE_LIST, V_DICT };
enum mode { VALUE, PACKET, ROW, PROCESSES };

typedef struct {
    uint32_t kind, count;
    uint64_t value;
} Record;

typedef struct {
    uint32_t start, payload, length, bytes;
    uint8_t kind, tag;
} Node;

typedef struct {
    const uint8_t *data;
    uint32_t table, count, offset_width, ref_width;
    Node objects;
    const uint32_t *pids;
    uint32_t pid_count;
    Record *output;
    uint32_t capacity, used, nodes;
} Parser;

static uint64_t read_be(const uint8_t *data, uint32_t width) {
    uint64_t value = 0;
    for (uint32_t i = 0; i < width; ++i) value = (value << 8) | data[i];
    return value;
}

static int node_at(const Parser *p, uint32_t index, Node *out) {
    if (index >= p->count) return 0;
    const uint8_t *data = p->data;
    uint64_t offset = read_be(data + p->table + index*p->offset_width, p->offset_width);
    if (offset < 8 || offset >= p->table) return 0;
    uint32_t start = (uint32_t)offset, cursor = start + 1;
    uint8_t kind = data[start] >> 4, tag = data[start] & 15;
    uint64_t length = tag, scale = 1;
    switch (kind) {
    case P_SIMPLE:
        if (tag != 0 && tag != 8 && tag != 9) return 0;
        length = 0;
        break;
    case P_INTEGER:
        if (tag > 4) return 0;
        length = 1u << tag;
        break;
    case P_REAL:
        if (tag != 2 && tag != 3) return 0;
        length = 1u << tag;
        break;
    case P_UID:
        if (tag >= 8) return 0;
        length = tag + 1u;
        break;
    case P_UTF16: case P_ARRAY: case P_DICT: case P_DATA: case P_ASCII:
        if (kind == P_UTF16) scale = 2;
        if (kind == P_ARRAY) scale = p->ref_width;
        if (kind == P_DICT) scale = 2u*p->ref_width;
        if (tag == 15) {
            if (cursor >= p->table || data[cursor] < 0x10 || data[cursor] > 0x13) return 0;
            uint32_t width = 1u << (data[cursor++] & 15);
            if (width > p->table - cursor) return 0;
            length = read_be(data + cursor, width);
            cursor += width;
        }
        break;
    default:
        return 0;
    }
    if (length > (p->table - cursor)/scale) return 0;
    *out = (Node){start, cursor, (uint32_t)length, (uint32_t)(length*scale), kind, tag};
    return 1;
}

/* The plist decoder reads even unreachable members of its raw object table.
 * Check all physical spans and references before interpreting the keyed graph. */
static int check_table(const Parser *p) {
    Node n;
    uint32_t prior_end = 8;
    for (uint32_t i = 0; i < p->count; ++i) {
        if (!node_at(p, i, &n) || n.start < prior_end) return 0;
        prior_end = n.payload + n.bytes;
        const uint8_t *data = p->data + n.payload;
        if (n.kind == P_ARRAY || n.kind == P_DICT) {
            for (uint32_t j = 0; j < n.bytes; j += p->ref_width) {
                uint64_t ref = read_be(data + j, p->ref_width);
                if (ref >= p->count) return 0;
                if (n.kind == P_DICT && j < n.bytes/2) {
                    Node key;
                    if (!node_at(p, (uint32_t)ref, &key) ||
                        (key.kind != P_ASCII && key.kind != P_UTF16)) return 0;
                }
            }
        } else if (n.kind == P_ASCII) {
            if (n.length > (256u << 10)) return 0;
            for (uint32_t j = 0; j < n.bytes; ++j) if (data[j] > 127) return 0;
        } else if (n.kind == P_UTF16) {
            if (n.length > (256u << 10)) return 0;
            for (uint32_t j = 0; j < n.bytes; j += 2) {
                uint8_t high = data[j];
                if (high >= 0xd8 && high <= 0xdb) {
                    j += 2;
                    if (j >= n.bytes || (data[j] & 0xfc) != 0xdc) return 0;
                } else if ((high & 0xfc) == 0xdc) return 0;
            }
        }
    }
    return 1;
}

static int child(const Parser *p, Node array, uint32_t index, Node *out) {
    if (index >= array.bytes/p->ref_width) return 0;
    uint64_t ref = read_be(p->data + array.payload + index*p->ref_width, p->ref_width);
    return ref < p->count && node_at(p, (uint32_t)ref, out);
}

static int named(const Parser *p, Node key, const char *name) {
    if (key.kind != P_ASCII && key.kind != P_UTF16) return 0;
    const uint8_t *start = p->data + key.payload;
    for (uint32_t i = 0; i < key.length; ++i) {
        if (!name[i]) return 0;
        if (key.kind == P_ASCII ? start[i] != (uint8_t)name[i] :
            start[2*i] != 0 || start[2*i+1] != (uint8_t)name[i]) return 0;
    }
    return name[key.length] == 0;
}

static int field(const Parser *p, Node dict, const char *name, Node *value) {
    if (dict.kind != P_DICT || dict.length > 32) return 0;
    int found = 0;
    for (uint32_t i = 0; i < dict.length; ++i) {
        Node key;
        if (!child(p, dict, i, &key)) return 0;
        if (named(p, key, name)) {
            if (found || !child(p, dict, dict.length + i, value)) return 0;
            found = 1;
        }
    }
    return found;
}

static int keyed(const Parser *p, Node uid, Node *value) {
    if (uid.kind != P_UID) return 0;
    uint64_t index = read_be(p->data + uid.payload, uid.length);
    if (index == 0) {
        *value = (Node){0};
        return 1;
    }
    return index < p->objects.length && child(p, p->objects, (uint32_t)index, value);
}

static int atom(const Parser *p, Node n, Record *out) {
    Record r = {V_NULL, 0, 0};
    const uint8_t *data = p->data + n.payload;
    switch (n.kind) {
    case P_SIMPLE:
        if (n.tag) r = (Record){V_BOOL, 0, n.tag == 9};
        break;
    case P_INTEGER:
        if (n.length == 16) {
            uint64_t high = read_be(data, 8), low = read_be(data+8, 8);
            if (high == 0) r = (Record){V_INT, 0, low};
            else if (high == UINT64_MAX && (low >> 63)) r = (Record){V_NEG, 0, low};
            else return 0;
        } else {
            r.value = read_be(data, n.length);
            r.kind = n.length == 8 && (r.value >> 63) ? V_NEG : V_INT;
        }
        break;
    case P_REAL:
        r = (Record){n.length == 4 ? V_REAL32 : V_REAL64, 0, read_be(data, n.length)};
        break;
    case P_ASCII: r = (Record){V_ASCII, n.bytes, n.payload}; break;
    case P_UTF16: r = (Record){V_UTF16, n.bytes, n.payload}; break;
    case P_DATA: r = (Record){V_DATA, n.bytes, n.payload}; break;
    default: return 0;
    }
    *out = r;
    return 1;
}

static int push(Parser *p, int emit, Record r) {
    if (!emit) return 1;
    if (p->used == p->capacity) return 0;
    p->output[p->used++] = r;
    return 1;
}

static int container(const Parser *p, Node n, uint32_t *kind, Node *keys, Node *values) {
    Node uid, meta, name;
    if (!field(p, n, "$class", &uid) || !keyed(p, uid, &meta) ||
        !field(p, meta, "$classname", &name)) return 0;
    if (named(p, name, "NSNull")) { *kind = V_NULL; return 1; }
    if (named(p, name, "NSDictionary") || named(p, name, "NSMutableDictionary")) *kind = V_DICT;
    else if (named(p, name, "NSArray")) *kind = V_LIST;
    else if (named(p, name, "NSMutableArray")) *kind = V_MUTABLE_LIST;
    else return 0;
    if (!field(p, n, "NS.objects", values) || values->kind != P_ARRAY) return 0;
    if (*kind != V_DICT) return 1;
    return field(p, n, "NS.keys", keys) && keys->kind == P_ARRAY && keys->length == values->length;
}

static int selected_pid(const Parser *p, Record key) {
    uint64_t id = key.value;
    if (key.kind == V_ASCII || key.kind == V_UTF16) {
        const uint8_t *data = p->data + key.value;
        uint32_t width = key.kind == V_ASCII ? 1 : 2;
        id = 0;
        if (!key.count || key.count > 10u*width || data[width-1] == '0') return 0;
        for (uint32_t i = 0; i < key.count; i += width) {
            uint8_t digit = data[i + width-1];
            if ((width == 2 && data[i]) || digit < '0' || digit > '9') return 0;
            id = id*10u + (digit - '0');
        }
    } else if (key.kind != V_INT) return 0;
    for (uint32_t i = 0; i < p->pid_count; ++i) if (id == p->pids[i]) return 1;
    return 0;
}

static int walk(Parser *p, Node n, uint32_t depth, enum mode mode, int emit) {
    if (depth > MAX_DEPTH || ++p->nodes > MAX_NODES) return 0;
    Record r;
    if (n.kind != P_DICT) {
        return mode == VALUE && atom(p, n, &r) && push(p, emit, r);
    }
    uint32_t kind;
    Node keys, values;
    if (!container(p, n, &kind, &keys, &values)) return 0;
    if (kind == V_NULL) return mode == VALUE && push(p, emit, (Record){V_NULL,0,0});
    if ((mode == ROW || mode == PROCESSES) && kind != V_DICT) return 0;
    uint32_t header = p->used;
    if (!push(p, emit, (Record){kind, 0, 0})) return 0;
    uint32_t emitted = 0;
    for (uint32_t i = 0; i < values.length; ++i) {
        Node uid, value;
        if (!child(p, values, i, &uid) || !keyed(p, uid, &value)) return 0;
        enum mode nested = mode == PACKET && kind != V_DICT ? ROW : VALUE;
        int keep = emit;
        if (kind == V_DICT) {
            Node key;
            if (depth == MAX_DEPTH || ++p->nodes > MAX_NODES ||
                !child(p, keys, i, &uid) || !keyed(p, uid, &key) || !atom(p, key, &r)) return 0;
            int text = r.kind == V_ASCII || r.kind == V_UTF16;
            if (!text && r.kind != V_INT && r.kind != V_NEG) return 0;
            if (mode == PROCESSES) keep = emit && selected_pid(p, r);
            if (mode == PACKET || mode == ROW) {
                if (!text) return 0;
                if (named(p, key, "Processes")) nested = PROCESSES;
                else if (!named(p, key, "SystemCPUUsage") && !named(p, key, "PerCPUUsage") &&
                         !named(p, key, "CPUCount") &&
                         !named(p, key, "EnabledCPUs") && !named(p, key, "StartMachAbsTime") &&
                         !named(p, key, "EndMachAbsTime")) keep = 0;
            }
            if (!push(p, keep, r)) return 0;
        }
        if (!walk(p, value, depth + 1, nested, keep)) return 0;
        if (keep) ++emitted;
    }
    if (mode == PACKET && kind != V_DICT && emitted > 128) return 0;
    if (emit) p->output[header].count = emitted;
    return 1;
}

EXPORT uint32_t ios_sysmon_abi(void) { return 1; }

EXPORT uint32_t ios_sysmon_project(const uint8_t *data, size_t size, const uint32_t *pids,
                                  uint32_t pid_count, Record *output, uint32_t capacity) {
    if (!data || size < 40 || size > MAX_BYTES || !pids || !pid_count || pid_count > MAX_PIDS ||
        !output || !capacity || capacity > MAX_OUTPUT) return 0;
    if (read_be(data, 8) != UINT64_C(0x62706c6973743030)) return 0;
    const uint8_t *trailer = data + size - 32;
    uint64_t count = read_be(trailer+8, 8), root = read_be(trailer+16, 8), table = read_be(trailer+24, 8);
    uint32_t offset_width = trailer[6], ref_width = trailer[7];
    if (!count || count > MAX_NODES || root >= count || !offset_width || offset_width > 8 ||
        !ref_width || ref_width > 8 || table < 8 || table > size-32 ||
        count*offset_width != size-32-table) return 0;
    Parser p = {data, (uint32_t)table, (uint32_t)count, offset_width, ref_width, {0},
                pids, pid_count, output, capacity, 0, 0};
    Node plist, value, top, uid, packet;
    Record version;
    if (!check_table(&p) || !node_at(&p, (uint32_t)root, &plist) ||
        !field(&p, plist, "$archiver", &value) || !named(&p, value, "NSKeyedArchiver") ||
        !field(&p, plist, "$version", &value) || !atom(&p, value, &version) ||
        version.kind != V_INT || version.value != 100000 ||
        !field(&p, plist, "$objects", &p.objects) || p.objects.kind != P_ARRAY ||
        !field(&p, plist, "$top", &top) || !field(&p, top, "root", &uid) ||
        !keyed(&p, uid, &packet) || !walk(&p, packet, 0, PACKET, 1)) return 0;
    return p.used;
}
