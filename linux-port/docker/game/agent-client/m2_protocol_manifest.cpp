// Emit a machine-readable manifest from the exact r40250 packet headers.
//
// This is intentionally compiled against the same headers as the game and the
// native client. It covers the packets currently used by the headless session;
// extending the manifest requires adding another typed entry here, so a changed
// packed layout fails at compile time instead of being copied from memory.

#include "stdafx.h"
#include "tables.h"
#include "packet.h"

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

struct Packet
{
    const char *direction;
    const char *name;
    uint16_t header;
    size_t struct_size;
    bool sequence;
    const Field *fields;
    size_t field_count;
};

#define FIELD(type, member) {#member, offsetof(type, member), sizeof(((type *)nullptr)->member)}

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

#define PACKET(direction, name, header, type, sequence, fields) \
    {direction, name, header, sizeof(type), sequence, fields, sizeof(fields) / sizeof((fields)[0])}
#define PACKET_NO_FIELDS(direction, name, header, type, sequence) \
    {direction, name, header, sizeof(type), sequence, nullptr, 0}

const Packet PACKETS[] = {
    PACKET("cg", "handshake", HEADER_CG_HANDSHAKE, TPacketCGHandshake, false, CG_HANDSHAKE_FIELDS),
    PACKET_NO_FIELDS("cg", "key_agreement", HEADER_CG_KEY_AGREEMENT, TPacketKeyAgreement, false),
    PACKET("cg", "login2", HEADER_CG_LOGIN2, TPacketCGLogin2, true, CG_LOGIN2_FIELDS),
    PACKET("cg", "login3", HEADER_CG_LOGIN3, TPacketCGLogin3, true, CG_LOGIN3_FIELDS),
    PACKET("cg", "character_select", HEADER_CG_CHARACTER_SELECT, TPacketCGPlayerSelect, true, CG_SELECT_FIELDS),
    PACKET_NO_FIELDS("cg", "enter_game", HEADER_CG_ENTERGAME, TPacketCGEnterGame, true),
    PACKET_NO_FIELDS("cg", "client_version2", HEADER_CG_CLIENT_VERSION2, TPacketCGClientVersion2, true),
    PACKET_NO_FIELDS("cg", "pong", HEADER_CG_PONG, BYTE, true),
    PACKET("cg", "move", HEADER_CG_MOVE, TPacketCGMove, true, CG_MOVE_FIELDS),
    PACKET("cg", "target", HEADER_CG_TARGET, TPacketCGTarget, true, CG_TARGET_FIELDS),
    PACKET("cg", "attack", HEADER_CG_ATTACK, TPacketCGAttack, true, CG_ATTACK_FIELDS),
    PACKET("cg", "item_pickup", HEADER_CG_ITEM_PICKUP, TPacketCGItemPickup, true, CG_ITEM_PICKUP_FIELDS),
    PACKET("cg", "item_use", HEADER_CG_ITEM_USE, TPacketCGItemUse, true, CG_ITEM_USE_FIELDS),
    PACKET("cg", "chat", HEADER_CG_CHAT, TPacketCGChat, true, CG_CHAT_FIELDS),
    PACKET("gc", "handshake", HEADER_GC_HANDSHAKE, TPacketGCHandshake, false, GC_HANDSHAKE_FIELDS),
    PACKET_NO_FIELDS("gc", "key_agreement", HEADER_GC_KEY_AGREEMENT, TPacketKeyAgreement, false),
    PACKET("gc", "phase", HEADER_GC_PHASE, TPacketGCPhase, false, GC_PHASE_FIELDS),
    PACKET_NO_FIELDS("gc", "key_agreement_completed", HEADER_GC_KEY_AGREEMENT_COMPLETED, TPacketKeyAgreementCompleted, false),
    PACKET_NO_FIELDS("gc", "ping", HEADER_GC_PING, TPacketGCPing, false),
    PACKET_NO_FIELDS("gc", "login_success_newslot", HEADER_GC_LOGIN_SUCCESS_NEWSLOT, TPacketGCLoginSuccess, false),
    PACKET_NO_FIELDS("gc", "login_failure", HEADER_GC_LOGIN_FAILURE, TPacketGCLoginFailure, false),
    PACKET("gc", "empire", HEADER_GC_EMPIRE, TPacketGCEmpire, false, GC_EMPIRE_FIELDS),
};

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

void emit_fields(const Packet &packet)
{
    std::cout << "[";
    for (size_t index = 0; index < packet.field_count; ++index)
    {
        if (index)
            std::cout << ",";
        const Field &field = packet.fields[index];
        std::cout << "{\"name\":" << json_string(field.name)
                  << ",\"offset\":" << field.offset
                  << ",\"size\":" << field.size << "}";
    }
    std::cout << "]";
}
}

int main()
{
    std::cout << "{\"schema_version\":1"
              << ",\"pointer_width\":" << sizeof(void *) * 8
              << ",\"long_size\":" << sizeof(long)
              << ",\"time_t_size\":" << sizeof(time_t)
              << ",\"source_header\":\"server/game/src/packet.h\""
              << ",\"packets\":[";

    for (size_t index = 0; index < sizeof(PACKETS) / sizeof(PACKETS[0]); ++index)
    {
        if (index)
            std::cout << ",";
        const Packet &packet = PACKETS[index];
        std::cout << "{\"direction\":" << json_string(packet.direction)
                  << ",\"name\":" << json_string(packet.name)
                  << ",\"header\":" << packet.header
                  << ",\"struct_size\":" << packet.struct_size
                  << ",\"wire_size\":" << packet.struct_size + (packet.sequence ? 1 : 0)
                  << ",\"sequence\":" << (packet.sequence ? "true" : "false")
                  << ",\"fields\":";
        emit_fields(packet);
        std::cout << "}";
    }

    std::cout << "]}\n";
    return 0;
}
