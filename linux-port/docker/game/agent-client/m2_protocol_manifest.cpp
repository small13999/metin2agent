// Emit compatibility metadata from the exact r40250 packet headers and the
// server's own client packet registration.  The fields below are deliberately
// explicit: this utility describes wire layouts, it does not invent a generic
// serializer from C++ object memory.

#include "stdafx.h"
#include "tables.h"
#include "packet.h"
#include "packet_info.h"
#include "m2_observer_packets.h"
#include <cstddef>
#include <cstdint>
#include <ctime>
#include <iostream>
#include <string>

namespace
{
struct Field
{
    const char *name;
    size_t offset;
    size_t size;
};

struct Length
{
    bool enabled;
    size_t offset;
    uint8_t width;
    size_t min_size;
    size_t max_size;
};

struct Layout
{
    const char *direction;
    uint16_t header;
    size_t struct_size;
    const Field *fields;
    size_t field_count;
    bool supported;
    const char *feature;
    Length length;
};

#define FIELD(type, member) {#member, offsetof(type, member), sizeof(((type *)nullptr)->member)}
#define NO_LENGTH {false, 0, 0, 0, 0}
#define LENGTH(type, member, minimum) \
    {true, offsetof(type, member), sizeof(((type *)nullptr)->member), minimum, 0xffff}
#define CG_LAYOUT(header, type, fields, supported) \
    {"cg", header, sizeof(type), fields, sizeof(fields) / sizeof((fields)[0]), supported, nullptr, NO_LENGTH}
#define CG_LAYOUT_NO_FIELDS(header, type, supported) \
    {"cg", header, sizeof(type), nullptr, 0, supported, nullptr, NO_LENGTH}
#define GC_LAYOUT(header, type, fields, supported) \
    {"gc", header, sizeof(type), fields, sizeof(fields) / sizeof((fields)[0]), supported, nullptr, NO_LENGTH}
#define GC_LAYOUT_NO_FIELDS(header, type, supported) \
    {"gc", header, sizeof(type), nullptr, 0, supported, nullptr, NO_LENGTH}

const Field CG_HANDSHAKE_FIELDS[] = {
    FIELD(TPacketCGHandshake, bHeader),
    FIELD(TPacketCGHandshake, dwHandshake),
    FIELD(TPacketCGHandshake, dwTime),
    FIELD(TPacketCGHandshake, lDelta),
};
const Field CG_LOGIN2_FIELDS[] = {
    FIELD(TPacketCGLogin2, header),
    FIELD(TPacketCGLogin2, login),
    FIELD(TPacketCGLogin2, dwLoginKey),
    FIELD(TPacketCGLogin2, adwClientKey),
};
const Field CG_LOGIN3_FIELDS[] = {
    FIELD(TPacketCGLogin3, header),
    FIELD(TPacketCGLogin3, login),
    FIELD(TPacketCGLogin3, passwd),
    FIELD(TPacketCGLogin3, adwClientKey),
};
const Field CG_SELECT_FIELDS[] = {
    FIELD(TPacketCGPlayerSelect, header),
    FIELD(TPacketCGPlayerSelect, index),
};
const Field CG_MOVE_FIELDS[] = {
    FIELD(TPacketCGMove, bHeader),
    FIELD(TPacketCGMove, bFunc),
    FIELD(TPacketCGMove, bArg),
    FIELD(TPacketCGMove, bRot),
    FIELD(TPacketCGMove, lX),
    FIELD(TPacketCGMove, lY),
    FIELD(TPacketCGMove, dwTime),
};
const Field CG_ATTACK_FIELDS[] = {
    FIELD(TPacketCGAttack, bHeader),
    FIELD(TPacketCGAttack, bType),
    FIELD(TPacketCGAttack, dwVID),
    FIELD(TPacketCGAttack, bCRCMagicCubeProcPiece),
    FIELD(TPacketCGAttack, bCRCMagicCubeFilePiece),
};
const Field CG_TARGET_FIELDS[] = {
    FIELD(TPacketCGTarget, header),
    FIELD(TPacketCGTarget, dwVID),
};
const Field CG_ITEM_PICKUP_FIELDS[] = {
    FIELD(TPacketCGItemPickup, header),
    FIELD(TPacketCGItemPickup, vid),
};
const Field CG_ITEM_USE_FIELDS[] = {
    FIELD(TPacketCGItemUse, header),
    FIELD(TPacketCGItemUse, Cell),
};
const Field CG_ITEM_MOVE_FIELDS[] = {
    FIELD(TPacketCGItemMove, header),
    FIELD(TPacketCGItemMove, Cell),
    FIELD(TPacketCGItemMove, CellTo),
    FIELD(TPacketCGItemMove, count),
};
const Field CG_CHAT_FIELDS[] = {
    FIELD(TPacketCGChat, header),
    FIELD(TPacketCGChat, size),
    FIELD(TPacketCGChat, type),
};

const Field GC_HANDSHAKE_FIELDS[] = {
    FIELD(TPacketGCHandshake, bHeader),
    FIELD(TPacketGCHandshake, dwHandshake),
    FIELD(TPacketGCHandshake, dwTime),
    FIELD(TPacketGCHandshake, lDelta),
};
const Field GC_PHASE_FIELDS[] = {
    FIELD(TPacketGCPhase, header),
    FIELD(TPacketGCPhase, phase),
};
const Field GC_EMPIRE_FIELDS[] = {
    FIELD(TPacketGCEmpire, bHeader),
    FIELD(TPacketGCEmpire, bEmpire),
};
const Field GC_CHARACTER_ADD_FIELDS[] = {
    FIELD(TPacketGCCharacterAdd, header),
    FIELD(TPacketGCCharacterAdd, dwVID),
    FIELD(TPacketGCCharacterAdd, angle),
    FIELD(TPacketGCCharacterAdd, x),
    FIELD(TPacketGCCharacterAdd, y),
    FIELD(TPacketGCCharacterAdd, z),
    FIELD(TPacketGCCharacterAdd, bType),
    FIELD(TPacketGCCharacterAdd, wRaceNum),
    FIELD(TPacketGCCharacterAdd, bMovingSpeed),
    FIELD(TPacketGCCharacterAdd, bAttackSpeed),
    FIELD(TPacketGCCharacterAdd, bStateFlag),
};
const Field GC_CHARACTER_ADDITIONAL_FIELDS[] = {
    FIELD(TPacketGCCharacterAdditionalInfo, header),
    FIELD(TPacketGCCharacterAdditionalInfo, dwVID),
    FIELD(TPacketGCCharacterAdditionalInfo, name),
    FIELD(TPacketGCCharacterAdditionalInfo, dwLevel),
};
const Field GC_CHARACTER_DEL_FIELDS[] = {
    FIELD(TPacketGCCharacterDelete, header),
    FIELD(TPacketGCCharacterDelete, id),
};
const Field GC_MAIN_CHARACTER_FIELDS[] = {
    FIELD(TPacketGCMainCharacter, header),
    FIELD(TPacketGCMainCharacter, dwVID),
    FIELD(TPacketGCMainCharacter, wRaceNum),
    FIELD(TPacketGCMainCharacter, szName),
    FIELD(TPacketGCMainCharacter, lx),
    FIELD(TPacketGCMainCharacter, ly),
    FIELD(TPacketGCMainCharacter, lz),
    FIELD(TPacketGCMainCharacter, empire),
    FIELD(TPacketGCMainCharacter, skill_group),
};
const Field GC_POINTS_FIELDS[] = {
    FIELD(TPacketGCPoints, header),
    FIELD(TPacketGCPoints, points),
};
const Field GC_POINT_CHANGE_FIELDS[] = {
    FIELD(TPacketGCPointChange, header),
    FIELD(TPacketGCPointChange, dwVID),
    FIELD(TPacketGCPointChange, type),
    FIELD(TPacketGCPointChange, amount),
    FIELD(TPacketGCPointChange, value),
};
const Field GC_MOVE_FIELDS[] = {
    FIELD(TPacketGCMove, bHeader),
    FIELD(TPacketGCMove, bFunc),
    FIELD(TPacketGCMove, bArg),
    FIELD(TPacketGCMove, bRot),
    FIELD(TPacketGCMove, dwVID),
    FIELD(TPacketGCMove, lX),
    FIELD(TPacketGCMove, lY),
    FIELD(TPacketGCMove, dwTime),
    FIELD(TPacketGCMove, dwDuration),
};
const Field GC_DEAD_FIELDS[] = {
    FIELD(TPacketGCDead, header),
    FIELD(TPacketGCDead, vid),
};
const Field GC_ITEM_SET_FIELDS[] = {
    FIELD(TPacketGCItemSet, header),
    FIELD(TPacketGCItemSet, Cell),
    FIELD(TPacketGCItemSet, vnum),
    FIELD(TPacketGCItemSet, count),
    FIELD(TPacketGCItemSet, flags),
    FIELD(TPacketGCItemSet, anti_flags),
    FIELD(TPacketGCItemSet, highlight),
    FIELD(TPacketGCItemSet, alSockets),
    FIELD(TPacketGCItemSet, aAttr),
};
const Field GC_ITEM_DEL_FIELDS[] = {
    FIELD(TPacketGCItemDelDeprecated, header),
    FIELD(TPacketGCItemDelDeprecated, Cell),
    FIELD(TPacketGCItemDelDeprecated, vnum),
    FIELD(TPacketGCItemDelDeprecated, count),
    FIELD(TPacketGCItemDelDeprecated, alSockets),
    FIELD(TPacketGCItemDelDeprecated, aAttr),
};
const Field GC_ITEM_UPDATE_FIELDS[] = {
    FIELD(TPacketGCItemUpdate, header),
    FIELD(TPacketGCItemUpdate, Cell),
    FIELD(TPacketGCItemUpdate, count),
    FIELD(TPacketGCItemUpdate, alSockets),
    FIELD(TPacketGCItemUpdate, aAttr),
};
const Field GC_GROUND_ADD_FIELDS[] = {
    FIELD(TPacketGCItemGroundAdd, bHeader),
    FIELD(TPacketGCItemGroundAdd, x),
    FIELD(TPacketGCItemGroundAdd, y),
    FIELD(TPacketGCItemGroundAdd, z),
    FIELD(TPacketGCItemGroundAdd, dwVID),
    FIELD(TPacketGCItemGroundAdd, dwVnum),
};
const Field GC_GROUND_DEL_FIELDS[] = {
    FIELD(TPacketGCItemGroundDel, bHeader),
    FIELD(TPacketGCItemGroundDel, dwVID),
};
const Field GC_OWNERSHIP_FIELDS[] = {
    FIELD(TPacketGCItemOwnership, bHeader),
    FIELD(TPacketGCItemOwnership, dwVID),
    FIELD(TPacketGCItemOwnership, szName),
};
const Field GC_AFFECT_ADD_FIELDS[] = {
    FIELD(TPacketGCAffectAdd, bHeader),
    FIELD(TPacketGCAffectAdd, elem),
};
const Field GC_AFFECT_REMOVE_FIELDS[] = {
    FIELD(TPacketGCAffectRemove, bHeader),
    FIELD(TPacketGCAffectRemove, dwType),
    FIELD(TPacketGCAffectRemove, bApplyOn),
};

// These are the layouts for packets emitted by the native client.  Every
// serializer remains handwritten in m2_headless_client.cpp; this table only
// exposes the fields needed for review and comparison.
const Layout CG_CHAT_LAYOUT = {
    "cg",
    HEADER_CG_CHAT,
    sizeof(TPacketCGChat),
    CG_CHAT_FIELDS,
    sizeof(CG_CHAT_FIELDS) / sizeof(CG_CHAT_FIELDS[0]),
    true,
    nullptr,
    LENGTH(TPacketCGChat, size, sizeof(TPacketCGChat)),
};
const Layout GC_CHAT_LAYOUT = {
    "gc",
    HEADER_GC_CHAT,
    sizeof(TPacketGCChat),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(TPacketGCChat, size, sizeof(TPacketGCChat)),
};
const Layout GC_WHISPER_LAYOUT = {
    "gc",
    HEADER_GC_WHISPER,
    sizeof(TPacketGCWhisper),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(TPacketGCWhisper, wSize, sizeof(TPacketGCWhisper)),
};
const Layout GC_SCRIPT_LAYOUT = {
    "gc",
    HEADER_GC_SCRIPT,
    sizeof(packet_script),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_script, size, sizeof(packet_script)),
};
const Layout GC_SYNC_POSITION_LAYOUT = {
    "gc",
    HEADER_GC_SYNC_POSITION,
    sizeof(TPacketGCSyncPosition),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(TPacketGCSyncPosition, wSize, sizeof(TPacketGCSyncPosition)),
};
const Layout GC_SHOP_LAYOUT = {
    "gc",
    HEADER_GC_SHOP,
    sizeof(TPacketGCShop),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(TPacketGCShop, size, sizeof(TPacketGCShop)),
};
const Layout GC_QUEST_INFO_LAYOUT = {
    "gc",
    HEADER_GC_QUEST_INFO,
    sizeof(packet_quest_info),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_quest_info, size, sizeof(packet_quest_info)),
};
const Layout GC_MESSENGER_LAYOUT = {
    "gc",
    HEADER_GC_MESSENGER,
    sizeof(packet_messenger),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_messenger, size, sizeof(packet_messenger)),
};
const Layout GC_GUILD_LAYOUT = {
    "gc",
    HEADER_GC_GUILD,
    sizeof(packet_guild),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_guild, size, sizeof(packet_guild)),
};
const Layout GC_DUNGEON_LAYOUT = {
    "gc",
    HEADER_GC_DUNGEON,
    sizeof(packet_dungeon),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_dungeon, size, sizeof(packet_dungeon)),
};
const Layout GC_NPC_POSITION_LAYOUT = {
    "gc",
    HEADER_GC_NPC_POSITION,
    sizeof(TPacketGCNPCPosition),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(TPacketGCNPCPosition, size, sizeof(TPacketGCNPCPosition)),
};
const Layout GC_SYMBOL_DATA_LAYOUT = {
    "gc",
    HEADER_GC_SYMBOL_DATA,
    sizeof(packet_symbol_data),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_symbol_data, size, sizeof(packet_symbol_data)),
};
const Layout GC_LAND_LIST_LAYOUT = {
    "gc",
    HEADER_GC_LAND_LIST,
    sizeof(packet_land_list),
    nullptr,
    0,
    true,
    nullptr,
    LENGTH(packet_land_list, size, sizeof(packet_land_list)),
};

const Layout TYPED_LAYOUTS[] = {
    CG_LAYOUT(HEADER_CG_HANDSHAKE, TPacketCGHandshake, CG_HANDSHAKE_FIELDS, true),
    CG_LAYOUT_NO_FIELDS(HEADER_CG_KEY_AGREEMENT, TPacketKeyAgreement, true),
    CG_LAYOUT(HEADER_CG_LOGIN2, TPacketCGLogin2, CG_LOGIN2_FIELDS, true),
    CG_LAYOUT(HEADER_CG_LOGIN3, TPacketCGLogin3, CG_LOGIN3_FIELDS, true),
    CG_LAYOUT(HEADER_CG_CHARACTER_SELECT, TPacketCGPlayerSelect, CG_SELECT_FIELDS, true),
    CG_LAYOUT_NO_FIELDS(HEADER_CG_ENTERGAME, TPacketCGEnterGame, true),
    CG_LAYOUT_NO_FIELDS(HEADER_CG_CLIENT_VERSION2, TPacketCGClientVersion2, true),
    CG_LAYOUT_NO_FIELDS(HEADER_CG_PONG, BYTE, true),
    CG_LAYOUT(HEADER_CG_MOVE, TPacketCGMove, CG_MOVE_FIELDS, true),
    CG_LAYOUT(HEADER_CG_TARGET, TPacketCGTarget, CG_TARGET_FIELDS, true),
    CG_LAYOUT(HEADER_CG_ATTACK, TPacketCGAttack, CG_ATTACK_FIELDS, true),
    CG_LAYOUT(HEADER_CG_ITEM_PICKUP, TPacketCGItemPickup, CG_ITEM_PICKUP_FIELDS, true),
    CG_LAYOUT(HEADER_CG_ITEM_USE, TPacketCGItemUse, CG_ITEM_USE_FIELDS, true),
    CG_LAYOUT(HEADER_CG_ITEM_MOVE, TPacketCGItemMove, CG_ITEM_MOVE_FIELDS, true),
    CG_CHAT_LAYOUT,

    GC_LAYOUT(HEADER_GC_HANDSHAKE, TPacketGCHandshake, GC_HANDSHAKE_FIELDS, true),
    GC_CHAT_LAYOUT,
    GC_WHISPER_LAYOUT,
    GC_SCRIPT_LAYOUT,
    GC_SYNC_POSITION_LAYOUT,
    GC_SHOP_LAYOUT,
    GC_QUEST_INFO_LAYOUT,
    GC_MESSENGER_LAYOUT,
    GC_GUILD_LAYOUT,
    GC_DUNGEON_LAYOUT,
    GC_NPC_POSITION_LAYOUT,
    GC_SYMBOL_DATA_LAYOUT,
    GC_LAND_LIST_LAYOUT,
    GC_LAYOUT(HEADER_GC_PHASE, TPacketGCPhase, GC_PHASE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_EMPIRE, TPacketGCEmpire, GC_EMPIRE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_CHARACTER_ADD, TPacketGCCharacterAdd, GC_CHARACTER_ADD_FIELDS, true),
    GC_LAYOUT(HEADER_GC_CHAR_ADDITIONAL_INFO, TPacketGCCharacterAdditionalInfo, GC_CHARACTER_ADDITIONAL_FIELDS, true),
    GC_LAYOUT(HEADER_GC_CHARACTER_DEL, TPacketGCCharacterDelete, GC_CHARACTER_DEL_FIELDS, true),
    GC_LAYOUT(HEADER_GC_MAIN_CHARACTER, TPacketGCMainCharacter, GC_MAIN_CHARACTER_FIELDS, true),
    GC_LAYOUT(HEADER_GC_MAIN_CHARACTER_OLD, TPacketGCMainCharacter, GC_MAIN_CHARACTER_FIELDS, true),
    GC_LAYOUT(HEADER_GC_CHARACTER_POINTS, TPacketGCPoints, GC_POINTS_FIELDS, true),
    GC_LAYOUT(HEADER_GC_AFFECT_ADD, TPacketGCAffectAdd, GC_AFFECT_ADD_FIELDS, true),
    GC_LAYOUT(HEADER_GC_AFFECT_REMOVE, TPacketGCAffectRemove, GC_AFFECT_REMOVE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_CHARACTER_POINT_CHANGE, TPacketGCPointChange, GC_POINT_CHANGE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_MOVE, TPacketGCMove, GC_MOVE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_DEAD, TPacketGCDead, GC_DEAD_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_SET, TPacketGCItemSet, GC_ITEM_SET_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_DEL, TPacketGCItemDelDeprecated, GC_ITEM_DEL_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_UPDATE, TPacketGCItemUpdate, GC_ITEM_UPDATE_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_GROUND_ADD, TPacketGCItemGroundAdd, GC_GROUND_ADD_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_GROUND_DEL, TPacketGCItemGroundDel, GC_GROUND_DEL_FIELDS, true),
    GC_LAYOUT(HEADER_GC_ITEM_OWNERSHIP, TPacketGCItemOwnership, GC_OWNERSHIP_FIELDS, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PING, TPacketGCPing, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_LOGIN_SUCCESS_NEWSLOT, TPacketGCLoginSuccess, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_LOGIN_FAILURE, TPacketGCLoginFailure, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_AUTH_SUCCESS, TPacketGCAuthSuccess, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_AUTH_SUCCESS_OPENID, TPacketGCAuthSuccessOpenID, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_CHARACTER_UPDATE, TPacketGCCharacterUpdate, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_CHARACTER_UPDATE_NEW, TPacketGCCharacterUpdate, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_STUN, TPacketGCStun, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_TIME, TPacketGCTime, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_CHANNEL, TPacketGCChannel, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_WALK_MODE, TPacketGCWalkMode, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_SKILL_GROUP, TPacketGCChangeSkillGroup, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_SKILL_LEVEL, TPacketGCSkillLevel, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_ITEM_USE, packet_item_use, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_MOTION, packet_motion, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_CHARACTER_POSITION, packet_position, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_TARGET, TPacketGCTarget, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_WARP, TPacketGCWarp, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_OWNERSHIP, TPacketGCOwnership, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_TARGET_CREATE, TPacketGCTargetCreate, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_TARGET_UPDATE, TPacketGCTargetUpdate, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_TARGET_DELETE, TPacketGCTargetDelete, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PARTY_ADD, TPacketGCPartyAdd, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PARTY_UPDATE, TPacketGCPartyUpdate, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PARTY_REMOVE, TPacketGCPartyRemove, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PARTY_LINK, TPacketGCPartyLink, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_PARTY_UNLINK, TPacketGCPartyUnlink, true),
    GC_LAYOUT_NO_FIELDS(HEADER_GC_DAMAGE_INFO, TPacketGCDamageInfo, true),
    GC_LAYOUT_NO_FIELDS(m2::HEADER_GC_OBSERVER_ADD, m2::ObserverAddPacket, true),
    GC_LAYOUT_NO_FIELDS(m2::HEADER_GC_OBSERVER_REMOVE, m2::ObserverRemovePacket, true),
    GC_LAYOUT_NO_FIELDS(m2::HEADER_GC_OBSERVER_MOVE, m2::ObserverMovePacket, true),
};

const Layout *find_layout(const char *direction, uint16_t header)
{
    for (const Layout &layout : TYPED_LAYOUTS)
    {
        if (std::string(layout.direction) == direction && layout.header == header)
            return &layout;
    }
    return nullptr;
}

std::string json_string(const char *value)
{
    std::string output = "\"";
    for (const unsigned char *cursor = reinterpret_cast<const unsigned char *>(value); *cursor; ++cursor)
    {
        if (*cursor == '\\' || *cursor == '"')
            output += '\\';
        output += static_cast<char>(*cursor);
    }
    output += '"';
    return output;
}

void emit_fields(const Layout *layout)
{
    std::cout << "[";
    if (layout)
    {
        for (size_t index = 0; index < layout->field_count; ++index)
        {
            if (index)
                std::cout << ",";
            const Field &field = layout->fields[index];
            std::cout << "{\"name\":" << json_string(field.name)
                      << ",\"offset\":" << field.offset
                      << ",\"size\":" << field.size << "}";
        }
    }
    std::cout << "]";
}

void emit_length(const Layout *layout)
{
    if (!layout || !layout->length.enabled)
    {
        std::cout << "null";
        return;
    }
    std::cout << "{\"offset\":" << layout->length.offset
              << ",\"width\":" << static_cast<unsigned>(layout->length.width)
              << ",\"min_size\":" << layout->length.min_size
              << ",\"max_size\":" << layout->length.max_size << "}";
}

void emit_features()
{
    bool first = true;
    std::cout << "[";
#define FEATURE(name) \
    do { if (!first) std::cout << ","; std::cout << json_string(name); first = false; } while (false)
#ifdef _IMPROVED_PACKET_ENCRYPTION_
    FEATURE("_IMPROVED_PACKET_ENCRYPTION_");
#endif
#ifdef __PET_SYSTEM__
    FEATURE("__PET_SYSTEM__");
#endif
#ifdef ENABLE_FLOOD_PRETECTION
    FEATURE("ENABLE_FLOOD_PRETECTION");
#endif
#ifdef __UDP_BLOCK__
    FEATURE("__UDP_BLOCK__");
#endif
#ifdef SUPPORT_BGM
    FEATURE("SUPPORT_BGM");
#endif
#ifdef __AUCTION__
    FEATURE("__AUCTION__");
#endif
#ifdef ENABLE_PROXY_IP
    FEATURE("ENABLE_PROXY_IP");
#endif
#ifdef M2_USE_POOL
    FEATURE("M2_USE_POOL");
#endif
#ifdef _USE_SERVER_KEY_
    FEATURE("_USE_SERVER_KEY_");
#endif
#ifdef FAST_SORT
    FEATURE("FAST_SORT");
#endif
#undef FEATURE
    std::cout << "]";
}

void emit_packet(
    const char *direction,
    uint16_t header,
    size_t struct_size,
    size_t wire_size,
    bool sequence,
    const char *name,
    bool supported,
    const Layout *layout
)
{
    std::cout << "{\"direction\":" << json_string(direction)
              << ",\"name\":" << json_string(name)
              << ",\"header\":" << header
              << ",\"struct_size\":" << struct_size
              << ",\"wire_size\":" << wire_size
              << ",\"sequence\":" << (sequence ? "true" : "false")
              << ",\"supported\":" << (supported ? "true" : "false")
              << ",\"fields\":";
    emit_fields(layout);
    std::cout << ",\"critical_field_offsets\":";
    emit_fields(layout);
    std::cout << ",\"length\":";
    emit_length(layout);
    std::cout << ",\"feature_flags\":[";
    if (layout && layout->feature)
        std::cout << json_string(layout->feature);
    std::cout << "]}";
}

}

int main()
{
    // The server's registration constructor is the source of truth for CG
    // sequence bytes and registered names.  Deliberately leak the object so its
    // destructor cannot create packet_info.txt as a build side effect.
    CPacketInfoCG *registry = new CPacketInfoCG();

    std::cout << "{\"schema_version\":2"
              << ",\"pointer_width\":" << sizeof(void *) * 8
              << ",\"long_size\":" << sizeof(long)
              << ",\"time_t_size\":" << sizeof(time_t)
              << ",\"target_architecture\":\""
#if defined(__i386__)
              << "i386"
#elif defined(__x86_64__)
              << "x86_64"
#elif defined(__aarch64__)
              << "aarch64"
#else
              << "unknown"
#endif
              << "\",\"endianness\":\"little\""
              << ",\"source_header\":\"server/game/src/packet.h\""
              << ",\"registration_source\":\"server/game/src/packet_info.cpp\""
              << ",\"active_feature_flags\":";
    emit_features();
    std::cout << ",\"fingerprint\":{";
    std::cout << "\"server_source_tree_sha256\":\""
#ifdef M2_SERVER_SOURCE_TREE_SHA256
              << M2_SERVER_SOURCE_TREE_SHA256
#else
              << "unavailable"
#endif
              << "\",\"linux_port_patch_sha256\":\""
#ifdef M2_LINUX_PORT_PATCH_SHA256
              << M2_LINUX_PORT_PATCH_SHA256
#else
              << "unavailable"
#endif
              << "\",\"build_id\":\"m2-r40250-protocol-manifest-v2\"}"
              << ",\"packets\":[";

    bool first = true;
    for (uint16_t header = 0; header <= 255; ++header)
    {
        int registered_size = 0;
        const char *registered_name = nullptr;
        if (!registry->Get(header, &registered_size, &registered_name))
            continue;
        const bool sequence = registry->IsSequence(header);
        const size_t struct_size = static_cast<size_t>(registered_size) - (sequence ? sizeof(BYTE) : 0);
        const Layout *layout = find_layout("cg", header);
        if (!first)
            std::cout << ",";
        first = false;
        emit_packet(
            "cg",
            header,
            layout ? layout->struct_size : struct_size,
            static_cast<size_t>(registered_size),
            sequence,
            registered_name,
            layout && layout->supported,
            layout
        );
    }

    for (const Layout &layout : TYPED_LAYOUTS)
    {
        if (std::string(layout.direction) != "gc")
            continue;
        if (!first)
            std::cout << ",";
        first = false;
        emit_packet(
            "gc",
            layout.header,
            layout.struct_size,
            layout.struct_size,
            false,
            "client-visible",
            layout.supported,
            &layout
        );
    }

    std::cout << "]}\n";
    return 0;
}
