// Source-independent item protocol test.
//
// Pins the exact r40250 item wire knowledge used by m2_headless_client.cpp
// without including the ignored proprietary source tree.  Every constant below
// is transcribed from the exact headers (common/length.h, common/item_length.h,
// common/tables.h, game/src/packet.h) and from the server's own send sites
// (game/src/char_item.cpp emits HEADER_GC_ITEM_DEL as the deprecated
// TPacketGCItemDelDeprecated shape).  If the native client and this pin ever
// disagree, one of them is wrong against the headers.

#include "m2_packet_stream.h"

#include <cstddef>
#include <cassert>
#include <map>
#include <string>
#include <cstring>
#include <iostream>
#include <string>
#include <vector>

namespace
{

#pragma pack(push, 1)

struct WireItemPos
{
    uint8_t window_type;
    uint16_t cell;
};
static_assert(sizeof(WireItemPos) == 3, "packed TItemPos is three bytes");
static_assert(offsetof(WireItemPos, window_type) == 0, "window offset");
static_assert(offsetof(WireItemPos, cell) == 1, "cell offset");

struct WireItemAttribute
{
    uint8_t bType;
    int16_t sValue;
};
static_assert(sizeof(WireItemAttribute) == 3, "packed attribute is three bytes");
static_assert(offsetof(WireItemAttribute, sValue) == 1, "value offset");

constexpr size_t WIRE_SOCKETS = 3;
constexpr size_t WIRE_ATTRIBUTES = 7;

struct WireItemSet
{
    uint8_t header;
    WireItemPos Cell;
    uint32_t vnum;
    uint8_t count;
    uint32_t flags;
    uint32_t anti_flags;
    bool highlight;
    int32_t alSockets[WIRE_SOCKETS];
    WireItemAttribute aAttr[WIRE_ATTRIBUTES];
};
static_assert(sizeof(WireItemSet) == 51, "TPacketGCItemSet wire size");
static_assert(offsetof(WireItemSet, vnum) == 4, "vnum offset");
static_assert(offsetof(WireItemSet, count) == 8, "count offset");
static_assert(offsetof(WireItemSet, flags) == 9, "flags offset");
static_assert(offsetof(WireItemSet, anti_flags) == 13, "anti flags offset");
static_assert(offsetof(WireItemSet, highlight) == 17, "highlight offset");
static_assert(offsetof(WireItemSet, alSockets) == 18, "sockets offset");
static_assert(offsetof(WireItemSet, aAttr) == 30, "attributes offset");

struct WireItemUpdate
{
    uint8_t header;
    WireItemPos Cell;
    uint8_t count;
    int32_t alSockets[WIRE_SOCKETS];
    WireItemAttribute aAttr[WIRE_ATTRIBUTES];
};
static_assert(sizeof(WireItemUpdate) == 38, "TPacketGCItemUpdate wire size");
static_assert(offsetof(WireItemUpdate, count) == 4, "update count offset");
static_assert(offsetof(WireItemUpdate, alSockets) == 5, "update sockets offset");
static_assert(offsetof(WireItemUpdate, aAttr) == 17, "update attributes offset");

// The actual on-wire delete shape: char_item.cpp sends this full struct with
// HEADER_GC_ITEM_DEL whenever an inventory/equipment/dragon-soul cell becomes
// empty.  The two-byte TPacketGCItemDel belongs to the separate safebox/mall
// headers and never travels under HEADER_GC_ITEM_DEL in r40250.
struct WireItemDelDeprecated
{
    uint8_t header;
    WireItemPos Cell;
    uint32_t vnum;
    uint8_t count;
    int32_t alSockets[WIRE_SOCKETS];
    WireItemAttribute aAttr[WIRE_ATTRIBUTES];
};
static_assert(sizeof(WireItemDelDeprecated) == 42, "deprecated delete wire size");
static_assert(offsetof(WireItemDelDeprecated, vnum) == 4, "delete vnum offset");
static_assert(offsetof(WireItemDelDeprecated, count) == 8, "delete count offset");
static_assert(offsetof(WireItemDelDeprecated, alSockets) == 9, "delete sockets offset");
static_assert(offsetof(WireItemDelDeprecated, aAttr) == 21, "delete attributes offset");

struct WireItemMove
{
    uint8_t header;
    WireItemPos Cell;
    WireItemPos CellTo;
    uint8_t count;
};
static_assert(sizeof(WireItemMove) == 8, "TPacketCGItemMove wire size");
static_assert(offsetof(WireItemMove, CellTo) == 4, "move destination offset");
static_assert(offsetof(WireItemMove, count) == 7, "move count offset");

#pragma pack(pop)

// Exact r40250 constants (EMisc/EWindows/EItemMisc and friends).
constexpr uint8_t WINDOW_RESERVED = 0;
constexpr uint8_t WINDOW_INVENTORY = 1;
constexpr uint8_t WINDOW_EQUIPMENT = 2;
constexpr uint8_t WINDOW_DRAGON_SOUL = 5;
constexpr uint16_t INVENTORY_CELLS = 90;
constexpr uint16_t WEAR_CELLS = 32;
constexpr uint16_t WEAR_WIRE_START = 90;                 // shared namespace
constexpr uint16_t BELT_START = 152;
constexpr uint16_t SHARED_NAMESPACE_END = 168;
constexpr uint32_t DRAGON_SOUL_CELLS = 960;              // 6 * 5 * 32
constexpr uint32_t STACK_MAX = 200;                      // ITEM_MAX_COUNT
constexpr uint8_t HEADER_GC_ITEM_SET = 21;
constexpr uint8_t HEADER_GC_ITEM_UPDATE = 25;
constexpr uint8_t HEADER_GC_ITEM_DEL = 20;
constexpr uint8_t HEADER_CG_ITEM_MOVE = 13;

WireItemPos wire_pos(uint8_t window, uint16_t cell)
{
    return WireItemPos{window, cell};
}

std::vector<uint8_t> struct_bytes(const void *value, size_t size)
{
    const auto *bytes = static_cast<const uint8_t *>(value);
    return std::vector<uint8_t>(bytes, bytes + size);
}

uint16_t read_le16(const std::vector<uint8_t> &bytes, size_t offset)
{
    return static_cast<uint16_t>(bytes[offset] | (bytes[offset + 1] << 8));
}

uint32_t read_le32(const std::vector<uint8_t> &bytes, size_t offset)
{
    return static_cast<uint32_t>(
        bytes[offset] |
        (bytes[offset + 1] << 8) |
        (bytes[offset + 2] << 16) |
        (static_cast<uint32_t>(bytes[offset + 3]) << 24)
    );
}

int16_t read_le_signed16(const std::vector<uint8_t> &bytes, size_t offset)
{
    return static_cast<int16_t>(read_le16(bytes, offset));
}

int32_t read_le_signed32(const std::vector<uint8_t> &bytes, size_t offset)
{
    return static_cast<int32_t>(read_le32(bytes, offset));
}

WireItemSet sample_item_set()
{
    WireItemSet packet{};
    packet.header = HEADER_GC_ITEM_SET;
    packet.Cell = wire_pos(WINDOW_INVENTORY, 12);
    packet.vnum = 1234;
    packet.count = STACK_MAX;
    packet.flags = 0x11u;
    packet.anti_flags = 0x20000000u;
    packet.highlight = true;
    packet.alSockets[0] = -1;
    packet.alSockets[1] = 28960;
    packet.alSockets[2] = -2147483647 - 1;
    packet.aAttr[0] = WireItemAttribute{1, 1500};
    packet.aAttr[1] = WireItemAttribute{2, -3000};
    packet.aAttr[6] = WireItemAttribute{255, -1};
    return packet;
}

WireItemUpdate sample_item_update()
{
    WireItemUpdate packet{};
    packet.header = HEADER_GC_ITEM_UPDATE;
    packet.Cell = wire_pos(WINDOW_INVENTORY, 12);
    packet.count = 37;
    packet.alSockets[0] = 4242;
    packet.alSockets[1] = -77;
    packet.aAttr[0] = WireItemAttribute{7, -1500};
    packet.aAttr[6] = WireItemAttribute{15, 32767};
    return packet;
}

WireItemDelDeprecated sample_item_delete()
{
    WireItemDelDeprecated packet{};
    packet.header = HEADER_GC_ITEM_DEL;
    packet.Cell = wire_pos(WINDOW_INVENTORY, WEAR_WIRE_START + 4); // wear weapon
    packet.vnum = 19;
    packet.count = 0;
    packet.alSockets[0] = -5;
    packet.aAttr[3] = WireItemAttribute{9, -1};
    return packet;
}

void test_exact_layout_pins()
{
    const WireItemSet set_packet = sample_item_set();
    const std::vector<uint8_t> bytes = struct_bytes(&set_packet, sizeof(set_packet));
    assert(bytes.size() == 51);
    assert(bytes[0] == HEADER_GC_ITEM_SET);
    assert(bytes[1] == WINDOW_INVENTORY);
    assert(read_le16(bytes, 2) == 12);
    assert(read_le32(bytes, 4) == 1234);
    assert(bytes[8] == STACK_MAX);
    assert(read_le32(bytes, 9) == 0x11u);
    assert(read_le32(bytes, 13) == 0x20000000u);
    assert(bytes[17] == 1);
    assert(read_le_signed32(bytes, 18) == -1);
    assert(read_le_signed32(bytes, 22) == 28960);
    assert(read_le_signed32(bytes, 26) == -2147483647 - 1);
    assert(bytes[30] == 1 && read_le_signed16(bytes, 31) == 1500);
    assert(bytes[33] == 2 && read_le_signed16(bytes, 34) == -3000);
    assert(bytes[48] == 255 && read_le_signed16(bytes, 49) == -1);

    const WireItemUpdate update_packet = sample_item_update();
    const std::vector<uint8_t> update_bytes =
        struct_bytes(&update_packet, sizeof(update_packet));
    assert(update_bytes.size() == 38);
    assert(update_bytes[0] == HEADER_GC_ITEM_UPDATE);
    assert(read_le16(update_bytes, 2) == 12);
    assert(update_bytes[4] == 37);
    assert(read_le_signed32(update_bytes, 5) == 4242);
    assert(read_le_signed32(update_bytes, 9) == -77);
    assert(update_bytes[17] == 7 && read_le_signed16(update_bytes, 18) == -1500);
    assert(update_bytes[35] == 15 && read_le_signed16(update_bytes, 36) == 32767);

    const WireItemDelDeprecated delete_packet = sample_item_delete();
    const std::vector<uint8_t> delete_bytes =
        struct_bytes(&delete_packet, sizeof(delete_packet));
    assert(delete_bytes.size() == 42);
    assert(delete_bytes[0] == HEADER_GC_ITEM_DEL);
    assert(delete_bytes[1] == WINDOW_INVENTORY);
    assert(read_le16(delete_bytes, 2) == WEAR_WIRE_START + 4);
    assert(read_le32(delete_bytes, 4) == 19);
    assert(delete_bytes[8] == 0);
    assert(read_le_signed32(delete_bytes, 9) == -5);
    assert(delete_bytes[30] == 9 && read_le_signed16(delete_bytes, 31) == -1);
}

m2::PacketRegistry item_registry(size_t delete_size)
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(HEADER_GC_ITEM_SET, "item_set", sizeof(WireItemSet)));
    registry.add(m2::fixed_packet(HEADER_GC_ITEM_UPDATE, "item_update", sizeof(WireItemUpdate)));
    registry.add(m2::fixed_packet(HEADER_GC_ITEM_DEL, "item_del", delete_size));
    registry.add(m2::fixed_packet(200, "ping", 1));
    return registry;
}

struct ParsedFrames
{
    std::vector<uint8_t> set_bytes;
    std::vector<uint8_t> update_bytes;
    std::vector<uint8_t> delete_bytes;
};

ParsedFrames frame_exactly(
    const std::vector<uint8_t> &wire,
    const std::vector<size_t> &chunk_sizes,
    size_t delete_size
)
{
    const m2::PacketRegistry registry = item_registry(delete_size);
    m2::PacketFramer framer(registry);
    ParsedFrames parsed;
    size_t offset = 0;
    size_t chunk_index = 0;
    while (offset < wire.size())
    {
        assert(chunk_index < chunk_sizes.size());
        const size_t chunk_size = std::min(wire.size() - offset, chunk_sizes[chunk_index]);
        ++chunk_index;
        const std::vector<m2::PacketFrame> frames = framer.push(
            wire.data() + offset,
            chunk_size
        );
        offset += chunk_size;
        for (const m2::PacketFrame &frame : frames)
        {
            if (frame.spec->header == HEADER_GC_ITEM_SET)
                parsed.set_bytes = frame.bytes;
            else if (frame.spec->header == HEADER_GC_ITEM_UPDATE)
                parsed.update_bytes = frame.bytes;
            else if (frame.spec->header == HEADER_GC_ITEM_DEL)
                parsed.delete_bytes = frame.bytes;
            else
                assert(frame.spec->header == 200);
        }
    }
    framer.finish();
    assert(framer.buffered_size() == 0);
    return parsed;
}

void test_framing_survives_exact_delete_packet()
{
    const WireItemSet set_packet = sample_item_set();
    const std::vector<uint8_t> set_bytes =
        struct_bytes(&set_packet, sizeof(WireItemSet));
    const WireItemUpdate update_packet = sample_item_update();
    const std::vector<uint8_t> update_bytes =
        struct_bytes(&update_packet, sizeof(WireItemUpdate));
    const WireItemDelDeprecated delete_packet = sample_item_delete();
    const std::vector<uint8_t> delete_bytes =
        struct_bytes(&delete_packet, sizeof(WireItemDelDeprecated));

    std::vector<uint8_t> wire;
    wire.insert(wire.end(), set_bytes.begin(), set_bytes.end());
    wire.push_back(200);
    wire.insert(wire.end(), delete_bytes.begin(), delete_bytes.end());
    wire.insert(wire.end(), update_bytes.begin(), update_bytes.end());
    wire.push_back(200);

    // Feed the whole stream in fixed chunks of 1..5 bytes: framing must stay
    // aligned across the exact deprecated delete packet every time.
    for (size_t chunk = 1; chunk <= 5; ++chunk)
    {
        const ParsedFrames parsed = frame_exactly(
            wire,
            std::vector<size_t>(wire.size(), chunk),
            sizeof(WireItemDelDeprecated)
        );
        assert(parsed.set_bytes == set_bytes);
        assert(parsed.update_bytes == update_bytes);
        assert(parsed.delete_bytes == delete_bytes);
    }
}

void test_legacy_delete_shape_desynchronizes()
{
    // Documents why the registry must carry the deprecated shape: registering
    // the two-byte TPacketGCItemDel under HEADER_GC_ITEM_DEL consumes only two
    // bytes of the 42-byte packet and hands the remaining forty to the next
    // header lookup, silently corrupting every later frame.
    const WireItemDelDeprecated delete_packet = sample_item_delete();
    std::vector<uint8_t> wire =
        struct_bytes(&delete_packet, sizeof(WireItemDelDeprecated));
    wire.push_back(200);

    bool misaligned = false;
    try
    {
        const ParsedFrames parsed = frame_exactly(wire, std::vector<size_t>(wire.size(), 3), 2);
        // Either the trailing ping disappears into the delete residue or the
        // framer fails closed; both prove the legacy registration unusable.
        misaligned = parsed.delete_bytes.size() != 2 ||
            !parsed.set_bytes.empty() ||
            !parsed.update_bytes.empty();
    }
    catch (const m2::PacketFramingError &)
    {
        misaligned = true;
    }
    assert(misaligned);
}

void test_cg_item_move_serialization()
{
    // Equipment wear cell 4 -> inventory cell 12, quantity 20.  The native
    // client converts normalized equipment cells onto the shared-namespace
    // wear cells 90..121 before serializing the packed TItemPos values.
    WireItemMove packet{};
    packet.header = HEADER_CG_ITEM_MOVE;
    packet.Cell = wire_pos(WINDOW_INVENTORY, WEAR_WIRE_START + 4);
    packet.CellTo = wire_pos(WINDOW_INVENTORY, 12);
    packet.count = 20;
    const std::vector<uint8_t> bytes = struct_bytes(&packet, sizeof(packet));
    assert(bytes.size() == 8);
    const std::vector<uint8_t> expected = {
        HEADER_CG_ITEM_MOVE,
        WINDOW_INVENTORY, 0x5E, 0x00,   // source cell 94 little-endian
        WINDOW_INVENTORY, 0x0C, 0x00,   // destination cell 12 little-endian
        20,
    };
    assert(bytes == expected);

    // Dragon-soul moves keep their own window byte.
    WireItemMove dragon_soul{};
    dragon_soul.header = HEADER_CG_ITEM_MOVE;
    dragon_soul.Cell = wire_pos(WINDOW_DRAGON_SOUL, 959);
    dragon_soul.CellTo = wire_pos(WINDOW_DRAGON_SOUL, 0);
    dragon_soul.count = STACK_MAX;
    const std::vector<uint8_t> dragon_bytes =
        struct_bytes(&dragon_soul, sizeof(dragon_soul));
    assert(dragon_bytes[1] == WINDOW_DRAGON_SOUL);
    assert(read_le16(dragon_bytes, 2) == 959);
    assert(dragon_bytes[4] == WINDOW_DRAGON_SOUL);
    assert(dragon_bytes[7] == STACK_MAX);
}

// Mirror of the native semantic-window conversion table.  Equipment arrives
// normalized 0..31 and maps onto wear cells 90..121; belt keeps its absolute
// shared-namespace cells; everything outside the ranges is rejected.
bool convert(
    const std::string &window,
    uint32_t cell,
    uint8_t *out_window,
    uint16_t *out_cell
)
{
    if (window == "inventory" && cell < INVENTORY_CELLS)
    {
        *out_window = WINDOW_INVENTORY;
        *out_cell = static_cast<uint16_t>(cell);
        return true;
    }
    if (window == "equipment" && cell < WEAR_CELLS)
    {
        *out_window = WINDOW_INVENTORY;
        *out_cell = static_cast<uint16_t>(WEAR_WIRE_START + cell);
        return true;
    }
    if (window == "dragon_soul" && cell < DRAGON_SOUL_CELLS)
    {
        *out_window = WINDOW_DRAGON_SOUL;
        *out_cell = static_cast<uint16_t>(cell);
        return true;
    }
    if (window == "belt" && cell >= BELT_START && cell < SHARED_NAMESPACE_END)
    {
        *out_window = WINDOW_INVENTORY;
        *out_cell = static_cast<uint16_t>(cell);
        return true;
    }
    return false;
}

void test_semantic_window_conversion()
{
    uint8_t window = 0;
    uint16_t cell = 0;

    assert(convert("inventory", 0, &window, &cell) && window == 1 && cell == 0);
    assert(convert("inventory", 89, &window, &cell) && window == 1 && cell == 89);
    assert(!convert("inventory", 90, &window, &cell));

    assert(convert("equipment", 0, &window, &cell) && window == 1 && cell == 90);
    assert(convert("equipment", 4, &window, &cell) && window == 1 && cell == 94);
    assert(convert("equipment", 31, &window, &cell) && window == 1 && cell == 121);
    assert(!convert("equipment", 32, &window, &cell));

    assert(convert("dragon_soul", 0, &window, &cell) && window == 5 && cell == 0);
    assert(convert("dragon_soul", 959, &window, &cell) && window == 5 && cell == 959);
    assert(!convert("dragon_soul", 960, &window, &cell));

    assert(convert("belt", 152, &window, &cell) && window == 1 && cell == 152);
    assert(convert("belt", 167, &window, &cell) && window == 1 && cell == 167);
    assert(!convert("belt", 151, &window, &cell));
    assert(!convert("belt", 168, &window, &cell));

    assert(!convert("safebox", 0, &window, &cell));
    assert(!convert("unknown", 0, &window, &cell));
}

// The shared inventory/equipment namespace makes an inventory coordinate and
// an equipment coordinate identical when their absolute cells match, mirroring
// TItemPos::IsSamePosition; the native move command must reject such pairs.
bool same_position(
    uint8_t left_window,
    uint16_t left_cell,
    uint8_t right_window,
    uint16_t right_cell
)
{
    if (left_window == right_window && left_cell == right_cell)
        return true;
    const bool left_shared =
        left_window == WINDOW_INVENTORY || left_window == WINDOW_EQUIPMENT;
    const bool right_shared =
        right_window == WINDOW_INVENTORY || right_window == WINDOW_EQUIPMENT;
    return left_shared && right_shared && left_cell == right_cell;
}

void test_shared_namespace_same_position()
{
    assert(same_position(WINDOW_INVENTORY, 12, WINDOW_INVENTORY, 12));
    assert(same_position(WINDOW_INVENTORY, 94, WINDOW_EQUIPMENT, 94));
    assert(same_position(WINDOW_EQUIPMENT, 94, WINDOW_INVENTORY, 94));
    assert(!same_position(WINDOW_INVENTORY, 12, WINDOW_INVENTORY, 13));
    assert(!same_position(WINDOW_INVENTORY, 12, WINDOW_DRAGON_SOUL, 12));
    assert(same_position(WINDOW_DRAGON_SOUL, 12, WINDOW_DRAGON_SOUL, 12));
}

void test_stack_bound_is_exact_maximum()
{
    // The count field is one unsigned wire byte and the exact stack maximum
    // is 200; the native parser refuses any record whose count exceeds it.
    assert(STACK_MAX == 200);
    WireItemSet set_packet = sample_item_set();
    assert(set_packet.count == STACK_MAX);
    assert(sizeof(set_packet.count) == 1);
}

// Mirror of the native record key. Initial worn-item SET packets observed from
// r40250 use EQUIPMENT with normalized wear cell 0..31. Later lifecycle packets
// can use INVENTORY with absolute cell 90..121. Both forms must address one
// record without colliding with inventory cell 0..31.
uint8_t canonical_window(uint8_t window)
{
    return window == WINDOW_EQUIPMENT ? WINDOW_INVENTORY : window;
}

uint16_t canonical_cell(uint8_t window, uint16_t cell)
{
    if (window == WINDOW_EQUIPMENT && cell < WEAR_CELLS)
        return static_cast<uint16_t>(WEAR_WIRE_START + cell);
    return cell;
}

uint32_t record_key(uint8_t window, uint16_t cell)
{
    return (static_cast<uint32_t>(canonical_window(window)) << 16) |
        canonical_cell(window, cell);
}

struct MirrorRecord
{
    uint32_t vnum = 0;
    uint8_t count = 0;
    int32_t socket0 = 0;
    int16_t attr0_value = 0;
};

void test_shared_window_lifecycle_aliases_one_record()
{
    assert(record_key(WINDOW_EQUIPMENT, 4) == record_key(WINDOW_INVENTORY, 94));
    assert(record_key(WINDOW_EQUIPMENT, 4) != record_key(WINDOW_INVENTORY, 4));
    assert(record_key(WINDOW_EQUIPMENT, 94) == record_key(WINDOW_INVENTORY, 94));
    assert(record_key(WINDOW_DRAGON_SOUL, 12) != record_key(WINDOW_INVENTORY, 12));

    std::map<uint32_t, MirrorRecord> store;

    // Initial wear SET uses normalized EQUIPMENT cell 4.
    WireItemSet wear_set = sample_item_set();
    wear_set.Cell = wire_pos(WINDOW_EQUIPMENT, 4);
    wear_set.vnum = 19;
    wear_set.count = 1;
    wear_set.alSockets[0] = -1;
    const MirrorRecord created{wear_set.vnum, wear_set.count, wear_set.alSockets[0], 0};
    store[record_key(wear_set.Cell.window_type, wear_set.Cell.cell)] = created;
    assert(store.size() == 1);

    // UPDATE under the absolute shared INVENTORY form must refresh the same
    // record instead of creating a second one.
    WireItemUpdate wear_update{};
    wear_update.header = HEADER_GC_ITEM_UPDATE;
    wear_update.Cell = wire_pos(WINDOW_INVENTORY, WEAR_WIRE_START + 4);
    wear_update.count = 37;
    wear_update.alSockets[0] = 4242;
    wear_update.aAttr[0] = WireItemAttribute{7, -1500};
    MirrorRecord &updated =
        store[record_key(wear_update.Cell.window_type, wear_update.Cell.cell)];
    assert(store.size() == 1);
    assert(updated.vnum == 19);
    updated.count = wear_update.count;
    updated.socket0 = wear_update.alSockets[0];
    updated.attr0_value = wear_update.aAttr[0].sValue;
    assert(store.begin()->second.count == 37);
    assert(store.begin()->second.socket0 == 4242);
    assert(store.begin()->second.attr0_value == -1500);

    // DELETE under either valid form removes that single record.
    store.erase(record_key(WINDOW_EQUIPMENT, 4));
    assert(store.empty());

    store[record_key(WINDOW_INVENTORY, WEAR_WIRE_START + 4)] = created;
    store.erase(record_key(WINDOW_INVENTORY, WEAR_WIRE_START + 4));
    assert(store.empty());
}

}

int main()
{
    test_exact_layout_pins();
    test_framing_survives_exact_delete_packet();
    test_legacy_delete_shape_desynchronizes();
    test_cg_item_move_serialization();
    test_semantic_window_conversion();
    test_shared_namespace_same_position();
    test_stack_bound_is_exact_maximum();
    test_shared_window_lifecycle_aliases_one_record();
    std::cout << "m2 item protocol tests passed\n";
    return 0;
}
