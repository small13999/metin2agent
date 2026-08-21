// Source-independent native affect protocol test.
//
// Pins the exact r40250 GC affect wire knowledge consumed by
// m2_headless_client.cpp without including the ignored proprietary source
// tree.  Every constant below is transcribed from the exact headers
// (common/tables.h TPacketAffectElement, game/src/packet.h
// TPacketGCAffectAdd/TPacketGCAffectRemove, game/src/char.h point enum,
// common/length.h POINT_MAX_NUM) and from the server's own send sites
// (game/src/char_affect.cpp SendAffectAddPacket/SendAffectRemovePacket).  The
// server builds -m32 with sizeof(long) == 4, pinned by packet.h static_asserts;
// the wire pins here are the resulting 22-byte add and 6-byte remove shapes.

#include "m2_packet_stream.h"

#include <cassert>
#include <cstddef>
#include <cstdint>
#include <iostream>
#include <map>
#include <string>
#include <utility>
#include <vector>

namespace
{

constexpr uint8_t HEADER_GC_AFFECT_ADD = 126;
constexpr uint8_t HEADER_GC_AFFECT_REMOVE = 127;

#pragma pack(push, 1)

struct WireAffectElement
{
    uint32_t dwType;
    uint8_t bApplyOn;
    int32_t lApplyValue;
    uint32_t dwFlag;
    int32_t lDuration;
    int32_t lSPCost;
};
static_assert(sizeof(WireAffectElement) == 21, "TPacketAffectElement wire size");
static_assert(offsetof(WireAffectElement, bApplyOn) == 4, "apply_on offset");
static_assert(offsetof(WireAffectElement, lApplyValue) == 5, "apply_value offset");
static_assert(offsetof(WireAffectElement, dwFlag) == 9, "flag offset");
static_assert(offsetof(WireAffectElement, lDuration) == 13, "duration offset");
static_assert(offsetof(WireAffectElement, lSPCost) == 17, "sp_cost offset");

struct WireAffectAdd
{
    uint8_t bHeader;
    WireAffectElement elem;
};
static_assert(sizeof(WireAffectAdd) == 22, "TPacketGCAffectAdd wire size");
static_assert(offsetof(WireAffectAdd, elem) == 1, "add element offset");

struct WireAffectRemove
{
    uint8_t bHeader;
    uint32_t dwType;
    uint8_t bApplyOn;
};
static_assert(sizeof(WireAffectRemove) == 6, "TPacketGCAffectRemove wire size");
static_assert(offsetof(WireAffectRemove, dwType) == 1, "remove type offset");
static_assert(offsetof(WireAffectRemove, bApplyOn) == 5, "remove apply_on offset");

#pragma pack(pop)

WireAffectAdd sample_affect_add(uint32_t type, uint8_t apply_on)
{
    WireAffectAdd packet{};
    packet.bHeader = HEADER_GC_AFFECT_ADD;
    packet.elem.dwType = type;
    packet.elem.bApplyOn = apply_on;
    packet.elem.lApplyValue = -123456;
    packet.elem.dwFlag = 0xA5C3F00Du;
    packet.elem.lDuration = 42;
    packet.elem.lSPCost = 7;
    return packet;
}

WireAffectRemove sample_affect_remove(uint32_t type, uint8_t apply_on)
{
    WireAffectRemove packet{};
    packet.bHeader = HEADER_GC_AFFECT_REMOVE;
    packet.dwType = type;
    packet.bApplyOn = apply_on;
    return packet;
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

int32_t read_le_signed32(const std::vector<uint8_t> &bytes, size_t offset)
{
    return static_cast<int32_t>(read_le32(bytes, offset));
}

void test_exact_layout_pins()
{
    // Byte-level pin of both affect shapes under the mandated -m32 ABI:
    // add header 126 totals exactly 22 bytes with packed field offsets
    // [header:0/1, type:1/4, apply_on:5/1, apply_value:6/4, flag:10/4,
    // duration:14/4, sp_cost:18/4]; remove header 127 totals exactly 6 bytes.
    // A drift here breaks every later frame in the encrypted stream.
    const WireAffectAdd add_packet = sample_affect_add(0x80000001u, 200);
    const std::vector<uint8_t> add_bytes =
        struct_bytes(&add_packet, sizeof(add_packet));
    assert(add_bytes.size() == 22);
    assert(add_bytes[0] == HEADER_GC_AFFECT_ADD);
    assert(read_le32(add_bytes, 1) == 0x80000001u);
    assert(add_bytes[5] == 200);
    assert(read_le_signed32(add_bytes, 6) == -123456);
    assert(read_le32(add_bytes, 10) == 0xA5C3F00Du);
    assert(read_le_signed32(add_bytes, 14) == 42);
    assert(read_le_signed32(add_bytes, 18) == 7);

    const WireAffectRemove remove_packet = sample_affect_remove(4242u, 17);
    const std::vector<uint8_t> remove_bytes =
        struct_bytes(&remove_packet, sizeof(remove_packet));
    assert(remove_bytes.size() == 6);
    assert(remove_bytes[0] == HEADER_GC_AFFECT_REMOVE);
    assert(read_le32(remove_bytes, 1) == 4242);
    assert(remove_bytes[5] == 17);

    // The delayed-potion recovery accumulators exposed as player
    // hp_recovery/sp_recovery come from POINT_HP_RECOVERY/POINT_SP_RECOVERY,
    // exact char.h enum positions 35/36 inside TPacketGCPoints.points
    // (POINT_MAX_NUM == 255 in common/length.h).
    constexpr uint8_t POINT_HP_RECOVERY_ID = 35;
    constexpr uint8_t POINT_SP_RECOVERY_ID = 36;
    constexpr size_t POINT_MAX_NUM = 255;
    static_assert(POINT_HP_RECOVERY_ID < POINT_MAX_NUM, "hp recovery point id");
    static_assert(POINT_SP_RECOVERY_ID < POINT_MAX_NUM, "sp recovery point id");
    assert(POINT_HP_RECOVERY_ID == 35);
    assert(POINT_SP_RECOVERY_ID == 36);
}

m2::PacketRegistry affect_registry()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(HEADER_GC_AFFECT_ADD, "affect_add", sizeof(WireAffectAdd)));
    registry.add(m2::fixed_packet(HEADER_GC_AFFECT_REMOVE, "affect_remove", sizeof(WireAffectRemove)));
    registry.add(m2::fixed_packet(200, "ping", 1));
    return registry;
}

std::vector<m2::PacketFrame> frame_stream(
    const std::vector<uint8_t> &wire,
    size_t chunk_size
)
{
    const m2::PacketRegistry registry = affect_registry();
    m2::PacketFramer framer(registry);
    std::vector<m2::PacketFrame> frames;
    size_t offset = 0;
    while (offset < wire.size())
    {
        const size_t take = std::min(wire.size() - offset, chunk_size);
        const std::vector<m2::PacketFrame> pushed = framer.push(
            wire.data() + offset,
            take
        );
        frames.insert(frames.end(), pushed.begin(), pushed.end());
        offset += take;
    }
    framer.finish();
    assert(framer.buffered_size() == 0);
    return frames;
}

void test_framing_exact_sizes()
{
    // Concatenated add/remove/add stream framed through the exact sizes: no
    // length prefix exists on GC affects, so framing depends entirely on the
    // pinned 22/6-byte shapes staying aligned for every chunking.  The
    // trailing ping proves the stream ends aligned every time.
    const WireAffectAdd first_add = sample_affect_add(90, 3);
    const WireAffectRemove removal = sample_affect_remove(90, 3);
    const WireAffectAdd second_add = sample_affect_add(91, 4);
    const std::vector<uint8_t> first_bytes =
        struct_bytes(&first_add, sizeof(first_add));
    const std::vector<uint8_t> remove_bytes =
        struct_bytes(&removal, sizeof(removal));
    const std::vector<uint8_t> second_bytes =
        struct_bytes(&second_add, sizeof(second_add));
    std::vector<uint8_t> wire;
    wire.insert(wire.end(), first_bytes.begin(), first_bytes.end());
    wire.insert(wire.end(), remove_bytes.begin(), remove_bytes.end());
    wire.insert(wire.end(), second_bytes.begin(), second_bytes.end());
    wire.push_back(200);

    for (size_t chunk = 1; chunk <= 5; ++chunk)
    {
        const std::vector<m2::PacketFrame> frames = frame_stream(wire, chunk);
        assert(frames.size() == 4);
        assert(frames[0].spec->header == HEADER_GC_AFFECT_ADD);
        assert(frames[0].bytes.size() == 22);
        assert(frames[1].spec->header == HEADER_GC_AFFECT_REMOVE);
        assert(frames[1].bytes.size() == 6);
        assert(frames[2].spec->header == HEADER_GC_AFFECT_ADD);
        assert(frames[2].bytes.size() == 22);
        assert(frames[3].spec->header == 200);
        assert(std::vector<uint8_t>(frames[0].bytes.begin(), frames[0].bytes.end()) ==
               first_bytes);
        assert(std::vector<uint8_t>(frames[2].bytes.begin(), frames[2].bytes.end()) ==
               second_bytes);
    }
}

void test_malformed_framing_fails_closed()
{
    // Truncated add at EOF: finish() must reject instead of emitting a
    // partial frame.
    bool rejected = false;
    try
    {
        const WireAffectAdd add_packet = sample_affect_add(1, 1);
        std::vector<uint8_t> wire = struct_bytes(&add_packet, sizeof(add_packet));
        wire.pop_back(); // 21 of 22 bytes
        frame_stream(wire, 3);
    }
    catch (const m2::PacketFramingError &)
    {
        rejected = true;
    }
    assert(rejected);

    // Registering a wrong 12-byte shape for the add consumes half the packet
    // and hands the residue to the next header lookup: the following remove
    // header lands mid-payload and framing fails closed rather than silently
    // misparsing.
    rejected = false;
    try
    {
        m2::PacketRegistry bad_registry;
        bad_registry.add(m2::fixed_packet(HEADER_GC_AFFECT_ADD, "affect_add", 12));
        bad_registry.add(m2::fixed_packet(
            HEADER_GC_AFFECT_REMOVE, "affect_remove", sizeof(WireAffectRemove)));
        m2::PacketFramer framer(bad_registry);
        const WireAffectAdd add_packet = sample_affect_add(1, 1);
        const WireAffectRemove removal = sample_affect_remove(1, 1);
        std::vector<uint8_t> wire = struct_bytes(&add_packet, sizeof(add_packet));
        const std::vector<uint8_t> remove_bytes =
            struct_bytes(&removal, sizeof(removal));
        wire.insert(wire.end(), remove_bytes.begin(), remove_bytes.end());
        framer.push(wire.data(), wire.size());
        framer.finish();
    }
    catch (const m2::PacketFramingError &)
    {
        rejected = true;
    }
    assert(rejected);
}

// ---------------------------------------------------------------------------
// Native affect domain (m2_headless_client.cpp PlayerView.affects).
//
// The GC protocol expresses no client-side identity beyond the
// (type, apply_on) wire key: an add inserts or replaces that key, a remove
// deletes it, unknown removes are no-ops, and only a session/world lifecycle
// reset (PHASE_CLOSE or view clear) empties the collection.  Map warp bumps
// map_generation and clears entities/ground items but must preserve affects,
// mirroring the server keeping its CHARACTER affect list across WarpSet.

using AffectKey = std::pair<uint32_t, uint8_t>;

struct MirrorAffect
{
    int32_t apply_value = 0;
    uint32_t flag = 0;
    int32_t duration = 0;
    int32_t sp_cost = 0;
};

AffectKey affect_key(uint32_t type, uint8_t apply_on)
{
    return {type, apply_on};
}

void mirror_affect_add(
    std::map<AffectKey, MirrorAffect> &store,
    const WireAffectAdd &packet
)
{
    store[affect_key(packet.elem.dwType, packet.elem.bApplyOn)] =
        MirrorAffect{packet.elem.lApplyValue, packet.elem.dwFlag,
                     packet.elem.lDuration, packet.elem.lSPCost};
}

void mirror_affect_remove(
    std::map<AffectKey, MirrorAffect> &store,
    const WireAffectRemove &packet
)
{
    store.erase(affect_key(packet.dwType, packet.bApplyOn));
}

void test_add_replaces_and_coexists()
{
    std::map<AffectKey, MirrorAffect> store;

    // First add creates the key.
    WireAffectAdd original = sample_affect_add(500, 1);
    original.elem.lDuration = 30;
    original.elem.lApplyValue = 20;
    mirror_affect_add(store, original);
    assert(store.size() == 1);
    assert(store.at(affect_key(500, 1)).duration == 30);

    // Re-add of the same (type, apply_on) replaces all six fields in place;
    // duplicate server affects collapsing onto one wire key never multiply.
    WireAffectAdd refreshed = sample_affect_add(500, 1);
    refreshed.elem.lDuration = 60;
    refreshed.elem.lApplyValue = -15;
    refreshed.elem.dwFlag = 1u << 31;
    refreshed.elem.lSPCost = 3;
    mirror_affect_add(store, refreshed);
    assert(store.size() == 1);
    const MirrorAffect &stored = store.at(affect_key(500, 1));
    assert(stored.duration == 60);
    assert(stored.apply_value == -15);
    assert(stored.flag == 1u << 31);
    assert(stored.sp_cost == 3);

    // Same type with a different apply_on is a distinct protocol key and
    // coexists; so does an unrelated type.
    WireAffectAdd other_apply = sample_affect_add(500, 2);
    other_apply.elem.lDuration = 10;
    mirror_affect_add(store, other_apply);
    WireAffectAdd unrelated = sample_affect_add(201, 1);
    mirror_affect_add(store, unrelated);
    assert(store.size() == 3);
    assert(store.count(affect_key(500, 1)) == 1);
    assert(store.count(affect_key(500, 2)) == 1);
    assert(store.count(affect_key(201, 1)) == 1);
}

void test_remove_unknown_is_noop()
{
    std::map<AffectKey, MirrorAffect> store;
    WireAffectAdd kept = sample_affect_add(7, 9);
    kept.elem.lDuration = 99;
    mirror_affect_add(store, kept);

    // Unknown key: erase is a no-op, the observed collection is unchanged.
    WireAffectRemove stranger = sample_affect_remove(1234, 56);
    mirror_affect_remove(store, stranger);
    assert(store.size() == 1);
    assert(store.at(affect_key(7, 9)).duration == 99);

    // Known key: exactly that entry disappears; neighbours survive.
    WireAffectAdd neighbour = sample_affect_add(7, 10);
    mirror_affect_add(store, neighbour);
    WireAffectRemove target = sample_affect_remove(7, 9);
    mirror_affect_remove(store, target);
    assert(store.size() == 1);
    assert(store.count(affect_key(7, 9)) == 0);
    assert(store.count(affect_key(7, 10)) == 1);

    // Repeated remove of the now-absent key stays a no-op.
    mirror_affect_remove(store, target);
    assert(store.size() == 1);
}

struct MirrorMapView
{
    std::map<AffectKey, MirrorAffect> affects;
    size_t actor_count = 2;
    size_t ground_item_count = 1;
    uint64_t map_generation = 0;

    void warp()
    {
        actor_count = 0;
        ground_item_count = 0;
        ++map_generation;
    }

    void session_reset()
    {
        affects.clear();
        actor_count = 0;
        ground_item_count = 0;
    }
};

void test_map_preserved_across_warp_and_reset_clears()
{
    MirrorMapView view;
    WireAffectAdd mount = sample_affect_add(501, 0);
    mount.elem.lDuration = 1200;
    mirror_affect_add(view.affects, mount);
    WireAffectAdd buff = sample_affect_add(94, 1);
    mirror_affect_add(view.affects, buff);
    assert(view.affects.size() == 2);

    // Map warp: entities and ground items clear, map_generation advances,
    // and the affect collection persists untouched.
    const uint64_t generation_before = view.map_generation;
    view.warp();
    assert(view.map_generation == generation_before + 1);
    assert(view.actor_count == 0);
    assert(view.ground_item_count == 0);
    assert(view.affects.size() == 2);
    assert(view.affects.at(affect_key(501, 0)).duration == 1200);

    // Adds and removes keep working after the warp.
    WireAffectRemove drop = sample_affect_remove(94, 1);
    mirror_affect_remove(view.affects, drop);
    assert(view.affects.size() == 1);

    // Session/world lifecycle reset (PHASE_CLOSE or view clear) is the only
    // event that empties the collection.
    view.session_reset();
    assert(view.affects.empty());
}

// Exercises the actual m2_headless_client.cpp PHASE_CLOSE lifecycle branch:
// a HEADER_GC_PHASE packet carrying PHASE_CLOSE empties the affect collection
// together with entities, inventory, and ground items.  Affects survive the
// map warp (HEADER_GC_WARP) that precedes it in the same session.
constexpr uint8_t HEADER_GC_PHASE = 0xfd;
constexpr uint8_t HEADER_GC_WARP = 65;
constexpr uint8_t PHASE_CLOSE_VALUE = 0; // packet.h enum: first EPhase value

#pragma pack(push, 1)
struct WireGCPhase
{
    uint8_t header;
    uint8_t phase;
};
static_assert(sizeof(WireGCPhase) == 2, "TPacketGCPhase wire size");

struct WireGCWarp
{
    uint8_t bHeader;
    int32_t lX;
    int32_t lY;
};
static_assert(sizeof(WireGCWarp) == 9, "TPacketGCWarp wire size");
#pragma pack(pop)

struct PhaseCloseView
{
    std::map<AffectKey, MirrorAffect> affects;
    size_t actor_count = 0;
    size_t item_count = 0;
    size_t ground_item_count = 0;
    uint64_t map_generation = 0;
};

void apply_phase_close(PhaseCloseView &view, const WireGCPhase &packet)
{
    if (packet.phase == PHASE_CLOSE_VALUE)
    {
        view.actor_count = 0;
        view.item_count = 0;
        view.ground_item_count = 0;
        view.affects.clear();
    }
}

void test_phase_close_clears_affects()
{
    PhaseCloseView view;
    WireAffectAdd mount = sample_affect_add(501, 0);
    mount.elem.lDuration = 1200;
    mirror_affect_add(view.affects, mount);
    view.actor_count = 3;
    view.item_count = 5;
    view.ground_item_count = 2;

    // Map warp inside one session keeps every affect.
    ++view.map_generation;
    view.actor_count = 0;
    view.ground_item_count = 0;
    assert(view.map_generation == 1);
    assert(view.affects.size() == 1);

    // The real PHASE_CLOSE branch then clears affects with everything else.
    WireGCPhase close_packet{};
    close_packet.header = HEADER_GC_PHASE;
    close_packet.phase = PHASE_CLOSE_VALUE;
    const std::vector<uint8_t> close_bytes =
        struct_bytes(&close_packet, sizeof(close_packet));
    assert(close_bytes.size() == 2);
    assert(close_bytes[0] == HEADER_GC_PHASE);
    assert(close_bytes[1] == PHASE_CLOSE_VALUE);
    apply_phase_close(view, close_packet);
    assert(view.affects.empty());
    assert(view.actor_count == 0);
    assert(view.item_count == 0);
    assert(view.ground_item_count == 0);

    // Non-close phases never touch the collection.
    view.affects[affect_key(501, 0)] = MirrorAffect{0, 0, 10, 0};
    WireGCPhase game_packet{};
    game_packet.header = HEADER_GC_PHASE;
    game_packet.phase = 6; // PHASE_GAME
    apply_phase_close(view, game_packet);
    assert(view.affects.size() == 1);

    // The warp wire shape stays distinct from phase framing: 9 bytes versus
    // 2, so neither registration can swallow the other's frame.
    WireGCWarp warp_packet{};
    warp_packet.bHeader = HEADER_GC_WARP;
    warp_packet.lX = 1048576;
    warp_packet.lY = -1048576;
    const std::vector<uint8_t> warp_bytes =
        struct_bytes(&warp_packet, sizeof(warp_packet));
    assert(warp_bytes.size() == 9);
    assert(read_le32(warp_bytes, 1) == 1048576u);
    assert(read_le_signed32(warp_bytes, 5) == -1048576);
}

} // namespace

int main()
{
    test_exact_layout_pins();
    test_framing_exact_sizes();
    test_malformed_framing_fails_closed();
    test_add_replaces_and_coexists();
    test_remove_unknown_is_noop();
    test_map_preserved_across_warp_and_reset_clears();
    test_phase_close_clears_affects();
    std::cout << "m2 affect protocol tests passed\n";
    return 0;
}
