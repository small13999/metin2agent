// Headless Metin2 login/session helper for the structured-agent MCP.
//
// stdin is a small private line protocol; stdout is one JSON object per command.
// The public API lives in agent-mcp/server.py. This process owns the encrypted
// TCP session so credentials never enter the game-core control spool.

#include "stdafx.h"
#include "cipher.h"
#include "tables.h"
#include "packet.h"
#include "char.h"
#include "m2_packet_stream.h"
#include "m2_attack_crc.h"
#include "m2_observer_packets.h"
#include "sequence.h"
#include <arpa/inet.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <cmath>
#include <sys/socket.h>
#include <unistd.h>

#include <cstddef>
#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <cstdint>
#include <limits>
#include <cstring>
#include <deque>
#include <iostream>
#include <memory>
#include <mutex>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <array>
#include <map>
#include <vector>

namespace
{
constexpr double MAX_CLIENT_MOVE_DISTANCE = 2500.0;
constexpr uint16_t INVENTORY_SLOT_COUNT = INVENTORY_MAX_NUM;
constexpr size_t LOGIN_LEN = LOGIN_MAX_LEN + 1;
constexpr size_t PASSWORD_LEN = PASSWD_MAX_LEN + 1;
constexpr size_t CHARACTER_LEN = CHARACTER_NAME_MAX_LEN + 1;
constexpr size_t PLAYER_COUNT = PLAYER_PER_ACCOUNT;

using HandshakePacket = TPacketGCHandshake;
using AttackPacket = TPacketCGAttack;
using MovePacket = TPacketCGMove;
using TargetPacket = TPacketCGTarget;
using ItemPickupPacket = TPacketCGItemPickup;
using ItemPosition = TItemPos;
using ItemUsePacket = TPacketCGItemUse;
using ChatPacket = TPacketCGChat;
using KeyAgreementPacket = TPacketKeyAgreement;
using Login3Packet = TPacketCGLogin3;
using Login2Packet = TPacketCGLogin2;
using ClientVersionPacket = TPacketCGClientVersion2;
using SimplePlayerPacket = TSimplePlayer;
using LoginSuccessPacket = TPacketGCLoginSuccess;

static_assert(sizeof(HandshakePacket) == 13, "handshake wire size");
static_assert(sizeof(KeyAgreementPacket) == 261, "key agreement wire size");
static_assert(sizeof(Login3Packet) == 65, "login3 wire size");
static_assert(sizeof(Login2Packet) == 52, "login2 wire size");
static_assert(sizeof(SimplePlayerPacket) == 63, "simple player wire size");
static_assert(sizeof(LoginSuccessPacket) == 329, "login success wire size");
static_assert(sizeof(ClientVersionPacket) == 67, "client version wire size");
static_assert(sizeof(AttackPacket) == 8, "attack wire size");
static_assert(sizeof(MovePacket) == 16, "move wire size");
static_assert(sizeof(TargetPacket) == 5, "target wire size");
static_assert(sizeof(ItemPickupPacket) == 5, "item pickup wire size");
static_assert(sizeof(ItemPosition) == 3, "item position wire size");
static_assert(sizeof(ChatPacket) == 4, "chat wire size");
static_assert(sizeof(TPacketGCCreateFly) == 10, "create fly wire size");
static_assert(sizeof(packet_quest_info) == 6, "quest info base wire size");
using ItemMovePacket = TPacketCGItemMove;
using ItemDeletePacket = TPacketGCItemDelDeprecated;
// Exact r40250 item wire layout authority: common/length.h (TItemPos, window
// and slot enums), common/item_length.h (socket/attribute/count limits),
// common/tables.h (TPlayerItemAttribute) and game/src/packet.h (packet
// structs).  The server sends HEADER_GC_ITEM_DEL as TPacketGCItemDelDeprecated
// (game/src/char_item.cpp), never as the two-byte TPacketGCItemDel.
static_assert(ITEM_SOCKET_MAX_NUM == 3, "item socket count wire size");
static_assert(ITEM_ATTRIBUTE_MAX_NUM == 7, "item attribute count wire size");
static_assert(ITEM_MAX_COUNT == 200, "exact item stack maximum");
static_assert(INVENTORY_MAX_NUM == 90, "inventory cell count");
static_assert(WEAR_MAX_NUM == 32, "wear cell count");
static_assert(DRAGON_SOUL_EQUIP_SLOT_START == 122, "dragon soul equip slot start");
static_assert(DRAGON_SOUL_EQUIP_RESERVED_SLOT_END == 152, "dragon soul equip slot end");
static_assert(BELT_INVENTORY_SLOT_START == 152, "belt inventory slot start");
static_assert(INVENTORY_AND_EQUIP_SLOT_MAX == 168, "shared namespace size");
static_assert(DRAGON_SOUL_INVENTORY_MAX_NUM == 960, "dragon soul inventory size");
static_assert(sizeof(ItemPosition) == 3, "packed TItemPos wire size");
static_assert(offsetof(ItemPosition, window_type) == 0, "TItemPos window offset");
static_assert(offsetof(ItemPosition, cell) == 1, "TItemPos cell offset");
static_assert(sizeof(TPlayerItemAttribute) == 3, "packed item attribute wire size");
static_assert(offsetof(TPlayerItemAttribute, bType) == 0, "attribute type offset");
static_assert(offsetof(TPlayerItemAttribute, sValue) == 1, "attribute value offset");
static_assert(sizeof(TPacketGCItemSet) == 51, "item set wire size");
static_assert(offsetof(TPacketGCItemSet, header) == 0, "item set header offset");
static_assert(offsetof(TPacketGCItemSet, Cell) == 1, "item set cell offset");
static_assert(offsetof(TPacketGCItemSet, vnum) == 4, "item set vnum offset");
static_assert(offsetof(TPacketGCItemSet, count) == 8, "item set count offset");
static_assert(offsetof(TPacketGCItemSet, flags) == 9, "item set flags offset");
static_assert(offsetof(TPacketGCItemSet, anti_flags) == 13, "item set anti flags offset");
static_assert(offsetof(TPacketGCItemSet, highlight) == 17, "item set highlight offset");
static_assert(offsetof(TPacketGCItemSet, alSockets) == 18, "item set sockets offset");
static_assert(offsetof(TPacketGCItemSet, aAttr) == 30, "item set attributes offset");
static_assert(sizeof(TPacketGCItemUpdate) == 38, "item update wire size");
static_assert(offsetof(TPacketGCItemUpdate, header) == 0, "item update header offset");
static_assert(offsetof(TPacketGCItemUpdate, Cell) == 1, "item update cell offset");
static_assert(offsetof(TPacketGCItemUpdate, count) == 4, "item update count offset");
static_assert(offsetof(TPacketGCItemUpdate, alSockets) == 5, "item update sockets offset");
static_assert(offsetof(TPacketGCItemUpdate, aAttr) == 17, "item update attributes offset");
static_assert(sizeof(TPacketGCItemDelDeprecated) == 42, "deprecated item delete wire size");
static_assert(offsetof(TPacketGCItemDelDeprecated, header) == 0, "item delete header offset");
static_assert(offsetof(TPacketGCItemDelDeprecated, Cell) == 1, "item delete cell offset");
static_assert(offsetof(TPacketGCItemDelDeprecated, vnum) == 4, "item delete vnum offset");
static_assert(offsetof(TPacketGCItemDelDeprecated, count) == 8, "item delete count offset");
static_assert(offsetof(TPacketGCItemDelDeprecated, alSockets) == 9, "item delete sockets offset");
static_assert(offsetof(TPacketGCItemDelDeprecated, aAttr) == 21, "item delete attributes offset");
static_assert(sizeof(TPacketGCItemDel) == 2, "safebox item delete wire size");
static_assert(sizeof(ItemMovePacket) == 8, "cg item move wire size");
static_assert(offsetof(TPacketCGItemMove, header) == 0, "cg item move header offset");
static_assert(offsetof(TPacketCGItemMove, Cell) == 1, "cg item move source offset");
static_assert(offsetof(TPacketCGItemMove, CellTo) == 4, "cg item move destination offset");
static_assert(offsetof(TPacketCGItemMove, count) == 7, "cg item move count offset");


constexpr size_t quest_info_packet_size(const uint8_t *data, size_t available)
{
    constexpr uint8_t IS_BEGIN = 1u << 0;
    constexpr uint8_t TITLE = 1u << 1;
    constexpr uint8_t CLOCK_NAME = 1u << 2;
    constexpr uint8_t CLOCK_VALUE = 1u << 3;
    constexpr uint8_t COUNTER_NAME = 1u << 4;
    constexpr uint8_t COUNTER_VALUE = 1u << 5;
    constexpr uint8_t ICON_FILE = 1u << 6;
    constexpr uint8_t KNOWN_FLAGS =
        IS_BEGIN | TITLE | CLOCK_NAME | CLOCK_VALUE |
        COUNTER_NAME | COUNTER_VALUE | ICON_FILE;

    if (available < sizeof(packet_quest_info))
        return 0;

    const uint8_t flags = data[offsetof(packet_quest_info, flag)];
    if (flags & static_cast<uint8_t>(~KNOWN_FLAGS))
        return m2::PACKET_NO_LENGTH;

    size_t size = sizeof(packet_quest_info);
    if (flags & IS_BEGIN)
        size += 1;
    if (flags & TITLE)
        size += 30 + 1;
    if (flags & CLOCK_NAME)
        size += 16 + 1;
    if (flags & CLOCK_VALUE)
        size += sizeof(int);
    if (flags & COUNTER_NAME)
        size += 16 + 1;
    if (flags & COUNTER_VALUE)
        size += sizeof(int);
    if (flags & ICON_FILE)
        size += 24 + 1;
    return size;
}

const m2::PacketRegistry &incoming_packet_registry()
{
    static const m2::PacketRegistry registry = [] {
        m2::PacketRegistry value;
        const auto fixed = [&value](uint8_t header, const char *name, size_t size) {
            value.add(m2::fixed_packet(header, name, size));
        };
        const auto sized = [&value](
            uint8_t header,
            const char *name,
            size_t offset,
            size_t minimum
        ) {
            value.add(m2::length_prefixed_packet(
                header,
                name,
                offset,
                sizeof(uint16_t),
                minimum,
                std::numeric_limits<uint16_t>::max()
            ));
        };

        fixed(HEADER_GC_HANDSHAKE, "handshake", sizeof(TPacketGCHandshake));
        fixed(HEADER_GC_KEY_AGREEMENT, "key_agreement", sizeof(TPacketKeyAgreement));
        fixed(HEADER_GC_KEY_AGREEMENT_COMPLETED, "key_agreement_completed", sizeof(TPacketKeyAgreementCompleted));
        fixed(HEADER_GC_PHASE, "phase", sizeof(TPacketGCPhase));
        fixed(HEADER_GC_PING, "ping", sizeof(TPacketGCPing));
        fixed(HEADER_GC_AUTH_SUCCESS, "auth_success", sizeof(TPacketGCAuthSuccess));
        fixed(HEADER_GC_AUTH_SUCCESS_OPENID, "auth_success_openid", sizeof(TPacketGCAuthSuccessOpenID));
        fixed(HEADER_GC_EMPIRE, "empire", sizeof(TPacketGCEmpire));
        fixed(HEADER_GC_LOGIN_SUCCESS_NEWSLOT, "login_success_newslot", sizeof(TPacketGCLoginSuccess));
        fixed(HEADER_GC_LOGIN_FAILURE, "login_failure", sizeof(TPacketGCLoginFailure));

        fixed(HEADER_GC_CHARACTER_ADD, "character_add", sizeof(TPacketGCCharacterAdd));
        fixed(HEADER_GC_CHAR_ADDITIONAL_INFO, "character_additional_info", sizeof(TPacketGCCharacterAdditionalInfo));
        fixed(HEADER_GC_CHARACTER_DEL, "character_del", sizeof(TPacketGCCharacterDelete));
        fixed(HEADER_GC_CHARACTER_UPDATE, "character_update", sizeof(TPacketGCCharacterUpdate));
        fixed(HEADER_GC_CHARACTER_UPDATE_NEW, "character_update_new", sizeof(TPacketGCCharacterUpdate));
        fixed(HEADER_GC_MAIN_CHARACTER_OLD, "main_character_old", sizeof(TPacketGCMainCharacter));
        fixed(HEADER_GC_MAIN_CHARACTER, "main_character", sizeof(TPacketGCMainCharacter));
        fixed(HEADER_GC_MAIN_CHARACTER3_BGM, "main_character3_bgm", sizeof(TPacketGCMainCharacter3_BGM));
        fixed(HEADER_GC_MAIN_CHARACTER4_BGM_VOL, "main_character4_bgm_vol", sizeof(TPacketGCMainCharacter4_BGM_VOL));
        fixed(HEADER_GC_CHARACTER_POINTS, "character_points", sizeof(TPacketGCPoints));
        fixed(HEADER_GC_CHARACTER_POINT_CHANGE, "character_point_change", sizeof(TPacketGCPointChange));
        fixed(HEADER_GC_STUN, "stun", sizeof(TPacketGCStun));
        fixed(HEADER_GC_DEAD, "dead", sizeof(TPacketGCDead));
        fixed(HEADER_GC_MOVE, "move", sizeof(TPacketGCMove));
        fixed(HEADER_GC_TIME, "time", sizeof(TPacketGCTime));
        fixed(HEADER_GC_CHANNEL, "channel", sizeof(TPacketGCChannel));
        fixed(HEADER_GC_WALK_MODE, "walk_mode", sizeof(TPacketGCWalkMode));
        fixed(HEADER_GC_SKILL_GROUP, "skill_group", sizeof(TPacketGCChangeSkillGroup));
        fixed(HEADER_GC_SKILL_LEVEL, "skill_level", sizeof(TPacketGCSkillLevel));
        fixed(HEADER_GC_ITEM_SET, "item_set", sizeof(TPacketGCItemSet));
        fixed(HEADER_GC_ITEM_DEL, "item_del", sizeof(ItemDeletePacket));
        fixed(HEADER_GC_ITEM_USE, "item_use", sizeof(packet_item_use));
        fixed(HEADER_GC_ITEM_UPDATE, "item_update", sizeof(TPacketGCItemUpdate));
        fixed(HEADER_GC_ITEM_GROUND_ADD, "item_ground_add", sizeof(TPacketGCItemGroundAdd));
        fixed(HEADER_GC_ITEM_GROUND_DEL, "item_ground_del", sizeof(TPacketGCItemGroundDel));
        fixed(HEADER_GC_ITEM_OWNERSHIP, "item_ownership", sizeof(TPacketGCItemOwnership));
        fixed(HEADER_GC_QUICKSLOT_ADD, "quickslot_add", sizeof(packet_quickslot_add));
        fixed(HEADER_GC_QUICKSLOT_DEL, "quickslot_del", sizeof(packet_quickslot_del));
        fixed(HEADER_GC_QUICKSLOT_SWAP, "quickslot_swap", sizeof(packet_quickslot_swap));
        fixed(HEADER_GC_MOTION, "motion", sizeof(packet_motion));
        fixed(HEADER_GC_SHOP_SIGN, "shop_sign", sizeof(TPacketGCShopSign));
        fixed(HEADER_GC_EXCHANGE, "exchange", sizeof(packet_exchange));
        fixed(HEADER_GC_CHARACTER_POSITION, "character_position", sizeof(packet_position));
        fixed(HEADER_GC_TARGET, "target", sizeof(TPacketGCTarget));
        fixed(HEADER_GC_WARP, "warp", sizeof(TPacketGCWarp));
        fixed(HEADER_GC_OWNERSHIP, "ownership", sizeof(TPacketGCOwnership));
        fixed(HEADER_GC_SEPCIAL_EFFECT, "special_effect", sizeof(TPacketGCSpecialEffect));
        fixed(HEADER_GC_AFFECT_ADD, "affect_add", sizeof(TPacketGCAffectAdd));
        fixed(HEADER_GC_AFFECT_REMOVE, "affect_remove", sizeof(TPacketGCAffectRemove));
        fixed(HEADER_GC_TARGET_CREATE, "target_create", sizeof(TPacketGCTargetCreate));
        fixed(HEADER_GC_TARGET_UPDATE, "target_update", sizeof(TPacketGCTargetUpdate));
        fixed(HEADER_GC_TARGET_DELETE, "target_delete", sizeof(TPacketGCTargetDelete));
        fixed(HEADER_GC_PARTY_ADD, "party_add", sizeof(TPacketGCPartyAdd));
        fixed(HEADER_GC_PARTY_UPDATE, "party_update", sizeof(TPacketGCPartyUpdate));
        fixed(HEADER_GC_PARTY_REMOVE, "party_remove", sizeof(TPacketGCPartyRemove));
        fixed(HEADER_GC_PARTY_LINK, "party_link", sizeof(TPacketGCPartyLink));
        fixed(HEADER_GC_PARTY_UNLINK, "party_unlink", sizeof(TPacketGCPartyUnlink));
        fixed(HEADER_GC_CREATE_FLY, "create_fly", sizeof(TPacketGCCreateFly));
        fixed(HEADER_GC_FLY_TARGETING, "fly_targeting", sizeof(TPacketGCFlyTargeting));
        fixed(HEADER_GC_DAMAGE_INFO, "damage_info", sizeof(TPacketGCDamageInfo));
        fixed(m2::HEADER_GC_OBSERVER_ADD, "observer_add", sizeof(m2::ObserverAddPacket));
        fixed(m2::HEADER_GC_OBSERVER_REMOVE, "observer_remove", sizeof(m2::ObserverRemovePacket));
        fixed(m2::HEADER_GC_OBSERVER_MOVE, "observer_move", sizeof(m2::ObserverMovePacket));

        sized(HEADER_GC_CHAT, "chat", offsetof(TPacketGCChat, size), sizeof(TPacketGCChat));
        sized(HEADER_GC_WHISPER, "whisper", offsetof(TPacketGCWhisper, wSize), sizeof(TPacketGCWhisper));
        sized(HEADER_GC_SCRIPT, "script", offsetof(packet_script, size), sizeof(packet_script));
        sized(HEADER_GC_SYNC_POSITION, "sync_position", offsetof(TPacketGCSyncPosition, wSize), sizeof(TPacketGCSyncPosition));
        sized(HEADER_GC_SHOP, "shop", offsetof(TPacketGCShop, size), sizeof(TPacketGCShop));
        value.add(m2::resolved_packet(
            HEADER_GC_QUEST_INFO,
            "quest_info",
            sizeof(packet_quest_info),
            sizeof(packet_quest_info) + 99,
            quest_info_packet_size
        ));
        sized(HEADER_GC_MESSENGER, "messenger", offsetof(packet_messenger, size), sizeof(packet_messenger));
        sized(HEADER_GC_GUILD, "guild", offsetof(packet_guild, size), sizeof(packet_guild));
        sized(HEADER_GC_DUNGEON, "dungeon", offsetof(packet_dungeon, size), sizeof(packet_dungeon));
        sized(HEADER_GC_NPC_POSITION, "npc_position", offsetof(TPacketGCNPCPosition, size), sizeof(TPacketGCNPCPosition));
        sized(HEADER_GC_SYMBOL_DATA, "symbol_data", offsetof(packet_symbol_data, size), sizeof(packet_symbol_data));
        sized(HEADER_GC_LAND_LIST, "land_list", offsetof(packet_land_list, size), sizeof(packet_land_list));
        return value;
    }();
    return registry;
}

using IncomingFrame = m2::PacketFrame;

class ClientError : public std::runtime_error
{
public:
    explicit ClientError(const std::string &message) : std::runtime_error(message) {}
};

std::string json_string(const std::string &value)
{
    std::ostringstream out;
    out << '"';
    for (unsigned char c : value)
    {
        switch (c)
        {
            case '"': out << "\\\""; break;
            case '\\': out << "\\\\"; break;
            case '\b': out << "\\b"; break;
            case '\f': out << "\\f"; break;
            case '\n': out << "\\n"; break;
            case '\r': out << "\\r"; break;
            case '\t': out << "\\t"; break;
            default:
                if (c < 0x20 || c > 0x7e)
                {
                    static const char hex[] = "0123456789abcdef";
                    out << "\\u00" << hex[c >> 4] << hex[c & 15];
                }
                else
                    out << static_cast<char>(c);
        }
    }
    out << '"';
    return out.str();
}

std::string fixed_string(const char *value, size_t length)
{
    size_t end = 0;
    while (end < length && value[end] != '\0')
        ++end;
    return std::string(value, end);
}

std::vector<std::string> split_tabs(const std::string &line)
{
    std::vector<std::string> fields;
    size_t begin = 0;
    while (true)
    {
        const size_t tab = line.find('\t', begin);
        fields.push_back(line.substr(begin, tab == std::string::npos ? tab : tab - begin));
        if (tab == std::string::npos)
            return fields;
        begin = tab + 1;
    }
}

int parse_port(const std::string &value)
{
    char *end = nullptr;
    errno = 0;
    const long parsed = std::strtol(value.c_str(), &end, 10);
    if (errno || !end || *end || parsed < 1 || parsed > 65535)
        throw ClientError("invalid TCP port");
    return static_cast<int>(parsed);
}
int32_t parse_int32(const std::string &value, const char *name)
{
    char *end = nullptr;
    errno = 0;
    const long long parsed = std::strtoll(value.c_str(), &end, 10);
    if (
        errno || !end || end == value.c_str() || *end ||
        parsed < std::numeric_limits<int32_t>::min() ||
        parsed > std::numeric_limits<int32_t>::max()
    )
        throw ClientError(std::string("invalid ") + name);
    return static_cast<int32_t>(parsed);
}

uint32_t parse_uint32(const std::string &value, const char *name)
{
    if (value.empty() || value[0] == '-')
        throw ClientError(std::string("invalid ") + name);
    char *end = nullptr;
    errno = 0;
    const unsigned long long parsed = std::strtoull(value.c_str(), &end, 10);
    if (
        errno || !end || end == value.c_str() || *end ||
        parsed > std::numeric_limits<uint32_t>::max()
    )
        throw ClientError(std::string("invalid ") + name);
    return static_cast<uint32_t>(parsed);
}

uint32_t parse_crc_environment(const char *name)
{
    const char *value = std::getenv(name);
    if (!value || !*value || value[0] == '-')
        throw ClientError(std::string("missing ") + name);

    char *end = nullptr;
    errno = 0;
    const unsigned long long parsed = std::strtoull(value, &end, 0);
    if (
        errno || !end || end == value || *end ||
        parsed > std::numeric_limits<uint32_t>::max()
    )
        throw ClientError(std::string("invalid ") + name);
    return static_cast<uint32_t>(parsed);
}

class AttackCrcState
{
public:
    void configure_from_environment()
    {
        crc_.clear();
        source_ = "unconfigured";

        const char *mode = std::getenv("M2_ATTACK_CRC_MODE");
        if (mode && *mode)
        {
            if (std::strcmp(mode, "zero") != 0)
                throw ClientError("M2_ATTACK_CRC_MODE must be zero");
            crc_.configure(0, 0);
            source_ = "zero-locale";
            return;
        }

        const char *process = std::getenv("M2_ATTACK_CRC_PROC");
        const char *file = std::getenv("M2_ATTACK_CRC_FILE");
        if ((!process || !*process) && (!file || !*file))
            return;
        if (!process || !*process || !file || !*file)
            throw ClientError("M2_ATTACK_CRC_PROC and M2_ATTACK_CRC_FILE are both required");

        crc_.configure(
            parse_crc_environment("M2_ATTACK_CRC_PROC"),
            parse_crc_environment("M2_ATTACK_CRC_FILE")
        );
        source_ = "reference-values";
    }

    void reset()
    {
        crc_.reset();
    }

    bool configured() const
    {
        return crc_.configured();
    }

    m2::AttackCrcPair next_pair()
    {
        return crc_.next_pair();
    }

    std::string status_json() const
    {
        std::ostringstream out;
        out << "{\"status\":" << json_string(configured() ? "ready" : "blocked")
            << ",\"source\":" << json_string(source_)
            << ",\"next_piece_index\":" << crc_.next_piece_index() << "}";
        return out.str();
    }

private:
    m2::AttackCrc crc_;
    std::string source_ = "unconfigured";
};

std::string action_json(const char *name)
{
    return std::string("{\"ok\":true,\"action\":{\"name\":") + json_string(name) +
        ",\"sent\":true,\"transport\":\"client-protocol-unverified\"}}";
}
uint64_t monotonic_millis()
{
    return static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now().time_since_epoch()
        ).count()
    );
}

class NativeTrace
{
public:
    void event(const char *name, const std::string &body)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!initialize_locked() || event_count_ >= max_events_)
            return;
        std::ostringstream line;
        line << "{\"schema_version\":1,\"event_id\":" << (event_count_ + 1)
             << ",\"monotonic_ms\":" << monotonic_millis()
             << ",\"event\":\"" << name << "\",\"body\":" << body << "}\n";
        const std::string serialized = line.str();
        if (bytes_written_ + serialized.size() > max_bytes_)
        {
            output_.close();
            enabled_ = false;
            return;
        }
        output_ << serialized;
        output_.flush();
        if (!output_)
        {
            output_.close();
            enabled_ = false;
            return;
        }
        bytes_written_ += serialized.size();
        ++event_count_;
    }

    void packet(const char *direction, uint8_t header, const char *name, size_t bytes)
    {
        std::ostringstream body;
        body << "{\"direction\":\"" << direction
             << "\",\"header\":" << static_cast<unsigned>(header)
             << ",\"name\":\"" << name
             << "\",\"wire_bytes\":" << bytes << "}";
        event("client_packet", body.str());
    }

    void move_action(
        uint8_t function,
        uint8_t argument,
        uint8_t rotation,
        int32_t x,
        int32_t y
    )
    {
        std::ostringstream body;
        body << "{\"name\":\"move\",\"function\":" << static_cast<unsigned>(function)
             << ",\"argument\":" << static_cast<unsigned>(argument)
             << ",\"rotation\":" << static_cast<unsigned>(rotation)
             << ",\"x\":" << x << ",\"y\":" << y << "}";
        event("action", body.str());
    }

    void attack_action(
        uint8_t attack_type,
        uint32_t target_vid,
        int32_t target_x,
        int32_t target_y,
        uint8_t crc_process_piece,
        uint8_t crc_file_piece
    )
    {
        std::ostringstream body;
        body << "{\"name\":\"attack\",\"attack_type\":" << static_cast<unsigned>(attack_type)
             << ",\"target_vid\":" << target_vid
             << ",\"target_x\":" << target_x
             << ",\"target_y\":" << target_y
             << ",\"crc_process_piece\":" << static_cast<unsigned>(crc_process_piece)
             << ",\"crc_file_piece\":" << static_cast<unsigned>(crc_file_piece)
             << ",\"crc_ready\":true}";
        event("action", body.str());
    }
    void item_move_action(
        const std::string &source_window,
        uint32_t source_cell,
        const std::string &destination_window,
        uint32_t destination_cell,
        uint32_t quantity
    )
    {
        std::ostringstream body;
        body << "{\"name\":\"item_move\",\"source\":{\"window\":"
             << json_string(source_window) << ",\"cell\":" << source_cell
             << "},\"destination\":{\"window\":" << json_string(destination_window)
             << ",\"cell\":" << destination_cell
             << "},\"quantity\":" << quantity << "}";
        event("action", body.str());
    }
    void item_observation(
        const char *name,
        uint8_t window,
        uint16_t cell,
        uint32_t vnum,
        uint8_t count
    )
    {
        std::ostringstream body;
        body << "{\"name\":" << json_string(name)
             << ",\"window\":" << static_cast<unsigned>(window)
             << ",\"cell\":" << cell
             << ",\"vnum\":" << vnum
             << ",\"count\":" << static_cast<unsigned>(count) << "}";
        event("observation", body.str());
    }

private:
    bool initialize_locked()
    {
        if (initialized_)
            return enabled_;
        initialized_ = true;
        const char *path = std::getenv("M2_AGENT_CLIENT_TRACE_FILE");
        if (!path || !*path)
            return false;
        max_events_ = parse_limit("M2_AGENT_CLIENT_TRACE_MAX_EVENTS", 10000, 1000000);
        max_bytes_ = parse_limit("M2_AGENT_CLIENT_TRACE_MAX_BYTES", 4 * 1024 * 1024, 64 * 1024 * 1024);
        output_.open(path, std::ios::out | std::ios::app);
        enabled_ = output_.good();
        if (enabled_)
        {
            output_.seekp(0, std::ios::end);
            const std::streamoff existing = output_.tellp();
            if (existing > 0)
                bytes_written_ = static_cast<size_t>(existing);
            if (bytes_written_ >= max_bytes_ || (event_count_ = count_existing_events(path, max_events_)) >= max_events_)
            {
                output_.close();
                enabled_ = false;
            }
        }
        return enabled_;
    }

    static size_t count_existing_events(const char *path, size_t limit)
    {
        std::ifstream existing(path, std::ios::binary);
        size_t count = 0;
        char buffer[4096];
        while (existing && count < limit)
        {
            existing.read(buffer, sizeof(buffer));
            const std::streamsize received = existing.gcount();
            for (std::streamsize index = 0; index < received && count < limit; ++index)
                if (buffer[index] == '\n')
                    ++count;
        }
        return count;
    }

    static size_t parse_limit(const char *name, size_t fallback, size_t maximum)
    {
        const char *value = std::getenv(name);
        if (!value || !*value)
            return fallback;
        char *end = nullptr;
        const unsigned long long parsed = std::strtoull(value, &end, 10);
        if (end == value || *end || parsed == 0)
            return fallback;
        return static_cast<size_t>(std::min<unsigned long long>(parsed, maximum));
    }

    std::mutex mutex_;
    std::ofstream output_;
    bool initialized_ = false;
    bool enabled_ = false;
    size_t event_count_ = 0;
    size_t bytes_written_ = 0;
    size_t max_events_ = 10000;
    size_t max_bytes_ = 4 * 1024 * 1024;
};

NativeTrace &native_trace()
{
    static NativeTrace trace;
    return trace;
}

void trace_intent(const char *name)
{
    native_trace().event("intent", std::string("{\"name\":\"") + name + "\"}");
}


class Wire
{
public:
    Wire()
        : fd_(-1), encrypted_(false), server_time_base_(0), local_time_base_(0),
          server_time_ready_(false) {}
    ~Wire() { close(); }

    Wire(const Wire &) = delete;
    Wire &operator=(const Wire &) = delete;

    void connect_to(const std::string &host, int port, uint8_t expected_phase)
    {
        close();
        addrinfo hints{};
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        addrinfo *addresses = nullptr;
        const std::string service = std::to_string(port);
        const int status = getaddrinfo(host.c_str(), service.c_str(), &hints, &addresses);
        if (status != 0)
            throw ClientError(std::string("cannot resolve server: ") + gai_strerror(status));

        for (addrinfo *address = addresses; address; address = address->ai_next)
        {
            fd_ = socket(address->ai_family, address->ai_socktype, address->ai_protocol);
            if (fd_ < 0)
                continue;
            if (::connect(fd_, address->ai_addr, address->ai_addrlen) == 0)
                break;
            ::close(fd_);
            fd_ = -1;
        }
        freeaddrinfo(addresses);
        if (fd_ < 0)
            throw ClientError("cannot connect to Metin2 server");

        timeval timeout{};
        timeout.tv_sec = 12;
        setsockopt(fd_, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        setsockopt(fd_, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
        negotiate(expected_phase);
    }

    void close()
    {
        if (fd_ >= 0)
        {
            shutdown(fd_, SHUT_RDWR);
            ::close(fd_);
            fd_ = -1;
        }
        encrypted_ = false;
        sequence_index_ = 0;
        server_time_ready_ = false;
    }

    uint32_t server_time() const
    {
        if (!server_time_ready_)
            throw ClientError("Metin2 server time is not synchronized");
        return server_time_base_ + (monotonic_time() - local_time_base_);
    }

    void send_encrypted(const void *data, size_t length)
    {
        std::vector<uint8_t> copy(static_cast<const uint8_t *>(data), static_cast<const uint8_t *>(data) + length);
        std::lock_guard<std::mutex> guard(send_mutex_);
        if (!encrypted_)
            throw ClientError("encrypted session is not ready");
        copy.push_back(gc_abSequence[sequence_index_]);
        sequence_index_ = (sequence_index_ + 1) % SEQUENCE_MAX_NUM;
        cipher_.Encrypt(copy.data(), copy.size());
        send_all(copy.data(), copy.size());
    }

    std::vector<uint8_t> receive_encrypted(size_t length)
    {
        std::vector<uint8_t> output(length);
        receive_all(output.data(), output.size());
        cipher_.Decrypt(output.data(), output.size());
        return output;
    }

    ssize_t receive_encrypted_some(uint8_t *buffer, size_t length)
    {
        const ssize_t received = recv(fd_, buffer, length, 0);
        if (received > 0)
            cipher_.Decrypt(buffer, static_cast<size_t>(received));
        return received;
    }

private:
    void negotiate(uint8_t expected_phase)
    {
        KeyAgreementPacket server_key{};
        bool have_key = false;
        for (int attempts = 0; attempts < 8 && !have_key; ++attempts)
        {
            uint8_t header = 0;
            receive_all(&header, 1);
            if (header == HEADER_GC_PHASE)
            {
                uint8_t ignored_phase = 0;
                receive_all(&ignored_phase, 1);
                continue;
            }
            if (header == HEADER_GC_HANDSHAKE)
            {
                HandshakePacket handshake{};
                handshake.bHeader = header;
                receive_all(reinterpret_cast<uint8_t *>(&handshake) + 1, sizeof(handshake) - 1);
                local_time_base_ = monotonic_time();
                server_time_base_ = handshake.dwTime + static_cast<uint32_t>(handshake.lDelta);
                server_time_ready_ = true;
                handshake.dwTime += static_cast<uint32_t>(handshake.lDelta) * 2u;
                handshake.lDelta = 0;
                send_all(&handshake, sizeof(handshake));
                continue;
            }
            if (header == HEADER_GC_KEY_AGREEMENT)
            {
                server_key.bHeader = header;
                receive_all(reinterpret_cast<uint8_t *>(&server_key) + 1, sizeof(server_key) - 1);
                have_key = true;
                break;
            }
            throw ClientError("unexpected packet during Metin2 handshake");
        }
        if (!have_key || server_key.wDataLength > sizeof(server_key.data))
            throw ClientError("Metin2 key agreement did not start");

        KeyAgreementPacket client_key{};
        client_key.bHeader = HEADER_CG_KEY_AGREEMENT;
        size_t data_length = sizeof(client_key.data);
        const size_t agreed_length = cipher_.Prepare(client_key.data, &data_length);
        if (!agreed_length || agreed_length > UINT16_MAX || data_length > UINT16_MAX)
            throw ClientError("could not prepare Metin2 key agreement");
        client_key.wAgreedLength = static_cast<uint16_t>(agreed_length);
        client_key.wDataLength = static_cast<uint16_t>(data_length);
        send_all(&client_key, sizeof(client_key));

        uint8_t completion[4]{};
        receive_all(completion, sizeof(completion));
        if (completion[0] != HEADER_GC_KEY_AGREEMENT_COMPLETED)
            throw ClientError("Metin2 key agreement completion was missing");
        if (!cipher_.Activate(true, server_key.wAgreedLength, server_key.data, server_key.wDataLength))
            throw ClientError("Metin2 key agreement failed");
        encrypted_ = true;

        const std::vector<uint8_t> phase = receive_encrypted(2);
        if (phase[0] != HEADER_GC_PHASE || phase[1] != expected_phase)
            throw ClientError("Metin2 server entered an unexpected protocol phase");
    }

    static uint32_t monotonic_time()
    {
        const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now().time_since_epoch()
        ).count();
        return static_cast<uint32_t>(elapsed);
    }

    void send_all(const void *data, size_t length)
    {
        const uint8_t *cursor = static_cast<const uint8_t *>(data);
        while (length)
        {
            const ssize_t written = send(fd_, cursor, length, MSG_NOSIGNAL);
            if (written <= 0)
                throw ClientError("Metin2 socket write failed");
            cursor += written;
            length -= static_cast<size_t>(written);
        }
    }

    void receive_all(void *data, size_t length)
    {
        uint8_t *cursor = static_cast<uint8_t *>(data);
        while (length)
        {
            const ssize_t received = recv(fd_, cursor, length, 0);
            if (received <= 0)
                throw ClientError(received == 0 ? "Metin2 server closed the connection" : "Metin2 socket read failed");
            cursor += received;
            length -= static_cast<size_t>(received);
        }
    }

    int fd_;
    bool encrypted_;
    uint32_t server_time_base_;
    uint32_t local_time_base_;
    bool server_time_ready_;
    size_t sequence_index_ = 0;
    Cipher cipher_;
    std::mutex send_mutex_;
};

class IncomingReader
{
public:
    explicit IncomingReader(Wire &wire)
        : wire_(wire), framer_(incoming_packet_registry()) {}

    IncomingFrame next()
    {
        while (pending_.empty())
        {
            uint8_t buffer[8192];
            const ssize_t received = wire_.receive_encrypted_some(buffer, sizeof(buffer));
            if (received <= 0)
            {
                throw ClientError(
                    received == 0
                        ? "Metin2 server closed the connection"
                        : "Metin2 socket read failed"
                );
            }
            std::vector<IncomingFrame> frames = framer_.push(
                buffer,
                static_cast<size_t>(received)
            );
            for (IncomingFrame &frame : frames)
                pending_.push_back(std::move(frame));
        }
        IncomingFrame frame = std::move(pending_.front());
        pending_.pop_front();
        return frame;
    }

    IncomingFrame next_non_ping()
    {
        while (true)
        {
            IncomingFrame frame = next();
            if (frame.spec->header != HEADER_GC_PING)
                return frame;
            const uint8_t pong = HEADER_CG_PONG;
            wire_.send_encrypted(&pong, sizeof(pong));
        }
    }

private:
    Wire &wire_;
    m2::PacketFramer framer_;
    std::deque<IncomingFrame> pending_;
};

struct Character
{
    size_t index;
    uint32_t id;
    std::string name;
    uint8_t job;
    uint8_t level;
    uint32_t play_minutes;
    int32_t x;
    int32_t y;
    uint16_t port;
    uint8_t skill_group;
};

struct ClientActor
{
    uint32_t vid = 0;
    std::string name;
    std::string kind = "character";
    uint16_t race = 0;
    int32_t level = 0;
    int32_t x = 0;
    int32_t y = 0;
    int32_t z = 0;
    uint8_t rotation = 0;
    bool dead = false;
    int32_t hp_percent = -1;
    uint32_t owner_vid = 0;
    uint32_t mount_vnum = 0;
};

struct ClientItemAttribute
{
    uint8_t type = 0;
    int16_t value = 0;
};

// One complete client-visible item record.  The r40250 GC item packets carry
// no database identity: window/cell plus the visible signature below is all
// the client ever learns, so nothing else may be invented here.
struct ClientInventoryItem
{
    uint8_t window = 0;
    uint16_t cell = 0;
    uint32_t vnum = 0;
    uint8_t count = 0;
    std::array<int32_t, ITEM_SOCKET_MAX_NUM> sockets{};
    std::array<ClientItemAttribute, ITEM_ATTRIBUTE_MAX_NUM> attributes{};
    uint32_t flags = 0;
    uint32_t anti_flags = 0;
    bool highlight = false;
};

// The exact server lifecycle addresses one wear slot in two equivalent forms:
// initial item sets use EQUIPMENT with a normalized wear cell (0..31), while
// later updates can use INVENTORY with the absolute shared cell (90..121).
// Canonicalize both onto the absolute INVENTORY namespace so they cannot
// collide with ordinary inventory cells or become two records.
uint8_t canonical_item_window(uint8_t window)
{
    return window == EQUIPMENT ? static_cast<uint8_t>(INVENTORY) : window;
}

uint16_t canonical_item_cell(uint8_t window, uint16_t cell)
{
    if (window == EQUIPMENT && cell < WEAR_MAX_NUM)
        return static_cast<uint16_t>(INVENTORY_MAX_NUM + cell);
    return cell;
}

uint32_t item_key(uint8_t window, uint16_t cell)
{
    return (static_cast<uint32_t>(canonical_item_window(window)) << 16) |
        canonical_item_cell(window, cell);
}

uint32_t item_key(const ItemPosition &position)
{
    return item_key(position.window_type, position.cell);
}

struct ItemLocation
{
    std::string window;
    uint16_t cell = 0;
    bool equipped = false;
};

// Normalizes one wire position into its semantic location.  INVENTORY and
// EQUIPMENT share one absolute cell namespace: cells 0..89 are inventory,
// 90..121 are the 32 wear slots (reported normalized as equipment 0..31),
// 122..151 are dragon-soul equip slots and 152..167 the belt inventory.
// Dragon-soul and belt records keep their exact source coordinates; they are
// not assigned ordinary equipment semantics in this tranche.
ItemLocation semantic_item_location(uint8_t window, uint16_t cell)
{
    if (window == DRAGON_SOUL_INVENTORY)
        return {"dragon_soul", cell, false};
    if (window == INVENTORY || window == EQUIPMENT)
    {
        if (cell < INVENTORY_MAX_NUM)
            return {"inventory", cell, false};
        if (cell < INVENTORY_MAX_NUM + WEAR_MAX_NUM)
            return {"equipment", static_cast<uint16_t>(cell - INVENTORY_MAX_NUM), true};
        if (cell < DRAGON_SOUL_EQUIP_RESERVED_SLOT_END)
            return {"dragon_soul_equip", cell, false};
        if (cell < INVENTORY_AND_EQUIP_SLOT_MAX)
            return {"belt", cell, false};
    }
    return {"unknown_window", cell, false};
}

struct ClientGroundItem
{
    uint32_t vid = 0;
    uint32_t vnum = 0;
    uint8_t count = 1;
    int32_t x = 0;
    int32_t y = 0;
    int32_t z = 0;
    std::string owner;
};

// Exact TPacketGCAffectAdd payload (packet.h): six fields, no client-side
// identity beyond the wire key.  duration is the server-provided remaining
// tick count at emission, never a wall-clock expiry.
struct ClientAffect
{
    uint32_t type = 0;
    uint8_t apply_on = 0;
    int32_t apply_value = 0;
    uint32_t flag = 0;
    int32_t duration = 0;
    int32_t sp_cost = 0;
};

// Open-shop snapshot as advertised by GC_SHOP START.  Entries with vnum 0
// are empty slots and dropped here so the JSON view only lists real offers.
struct ClientShopItem
{
    uint32_t vnum = 0;
    uint32_t price = 0;
    uint8_t count = 0;
    uint8_t display_pos = 0;
};

struct ClientShop
{
    bool open = false;
    uint32_t owner_vid = 0;
    std::vector<ClientShopItem> items;

    void clear()
    {
        open = false;
        owner_vid = 0;
        items.clear();
    }
};

struct PlayerView
{
    uint8_t phase = PHASE_CLOSE;
    uint64_t sequence = 0;
    uint64_t map_generation = 0;
    bool player_received = false;
    uint32_t player_vid = 0;
    std::string player_name;
    uint16_t player_race = 0;
    uint8_t player_empire = 0;
    int32_t player_x = 0;
    int32_t player_y = 0;
    int32_t player_z = 0;
    uint8_t player_rotation = 0;
    std::string player_position_source;
    uint8_t player_skill_group = 0;
    uint32_t player_mount_vnum = 0;
    std::array<int32_t, POINT_MAX_NUM> points{};
    bool points_received = false;
    std::map<uint32_t, ClientActor> actors;
    std::map<uint32_t, ClientInventoryItem> items;
    std::map<uint32_t, ClientGroundItem> ground_items;
    // Client-visible affects keyed by the only identity the GC protocol
    // expresses: the (type, apply_on) pair.  An add inserts or replaces that
    // key; a remove deletes it.  Duplicate server-side affects that collapse
    // onto one wire key are not distinguishable client-side, so no occurrence
    // identity is manufactured here.
    std::map<std::pair<uint32_t, uint8_t>, ClientAffect> affects;

    ClientShop shop;

    void clear()
    {
        *this = PlayerView{};
    }
};

class HeadlessClient
{
public:
    HeadlessClient()
        : auth_port_(0), game_port_(0), connected_game_port_(0), login_key_(0),
          in_world_(false), player_x_(0), player_y_(0),
          observation_valid_(false), target_vid_(0), draining_(false) {}

    ~HeadlessClient() { reset(); }

    void create(const std::string &host, int auth_port, int game_port, const std::string &login, const std::string &password)
    {
        trace_intent("client_create");
        reset();
        attack_crc_.configure_from_environment();
        if (login.empty() || login.size() >= LOGIN_LEN || password.empty() || password.size() >= PASSWORD_LEN)
            throw ClientError("login or password exceeds the Metin2 protocol limit");
        host_ = host;
        auth_port_ = auth_port;
        game_port_ = game_port;
        login_ = login;
        std::random_device random;
        for (uint32_t &key : client_key_)
            key = (static_cast<uint32_t>(random()) << 16) ^ static_cast<uint32_t>(random());

        Wire auth;
        auth.connect_to(host_, auth_port_, PHASE_AUTH);
        Login3Packet request{};
        request.header = HEADER_CG_LOGIN3;
        std::memcpy(request.login, login.data(), login.size());
        std::memcpy(request.passwd, password.data(), password.size());
        std::memcpy(request.adwClientKey, client_key_, sizeof(client_key_));
        auth.send_encrypted(&request, sizeof(request));
        native_trace().packet("outgoing", HEADER_CG_LOGIN3, "login3", sizeof(request));
        login_key_ = read_auth_result(auth);
        auth.close();
        connect_game(game_port_);
    }

    const std::vector<Character> &characters() const
    {
        if (!game_)
            throw ClientError("m2Client.create() has not completed");
        return characters_;
    }

    std::string attack_crc_status() const
    {
        return std::string("{\"ok\":true,\"attack_crc\":") + attack_crc_.status_json() + "}";
    }

    std::string player_view() const
    {
        native_trace().event("observation", "{\"name\":\"state\"}");
        require_world();
        if (!observation_valid_ || !draining_)
            throw ClientError("client packet observation is unavailable");
        return player_view_json();
    }

    Character select(size_t index)
    {
        trace_intent("login_with_character");
        if (!game_ || index >= characters_.size() || characters_[index].id == 0)
            throw ClientError("character index is unavailable");
        Character selected = characters_[index];
        if (selected.port && selected.port != connected_game_port_)
        {
            connect_game(selected.port);
            if (index >= characters_.size() || characters_[index].id != selected.id)
                throw ClientError("character list changed while routing to its game core");
            selected = characters_[index];
        }

        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            view_.clear();
        }
        player_x_ = selected.x;
        player_y_ = selected.y;
        target_vid_ = 0;
        start_drain();

        const uint8_t request[2] = {HEADER_CG_CHARACTER_SELECT, static_cast<uint8_t>(index)};
        game_->send_encrypted(request, sizeof(request));
        native_trace().packet("outgoing", HEADER_CG_CHARACTER_SELECT, "character_select", sizeof(request));
        wait_for_phase(PHASE_LOADING);
        ClientVersionPacket version{};
        version.header = HEADER_CG_CLIENT_VERSION2;
        std::strcpy(version.filename, "m2-headless-client");
        std::strcpy(version.timestamp, "1215955205");
        game_->send_encrypted(&version, sizeof(version));
        native_trace().packet("outgoing", HEADER_CG_CLIENT_VERSION2, "client_version", sizeof(version));

        const uint8_t enter = HEADER_CG_ENTERGAME;
        game_->send_encrypted(&enter, sizeof(enter));
        native_trace().packet("outgoing", HEADER_CG_ENTERGAME, "entergame", sizeof(enter));
        in_world_ = true;
        observation_valid_ = true;
        wait_for_initial_view();
        return selected;
    }
    void reset()
    {
        observation_valid_ = false;
        draining_ = false;
        if (game_)
            game_->close();
        if (drain_thread_.joinable())
            drain_thread_.join();
        game_.reset();
        characters_.clear();
        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            view_.clear();
        }
        login_.clear();
        login_key_ = 0;
        connected_game_port_ = 0;
        in_world_ = false;
        player_x_ = 0;
        player_y_ = 0;
        target_vid_ = 0;
        attack_crc_.reset();
    }

    std::string move_state(
        int32_t packet_x,
        int32_t packet_y,
        int32_t actual_x,
        int32_t actual_y,
        uint32_t rotation
    )
    {
        trace_intent("move_state");
        require_world();
        const double dx = static_cast<double>(packet_x) - player_x_;
        const double dy = static_cast<double>(packet_y) - player_y_;
        if (std::hypot(dx, dy) > MAX_CLIENT_MOVE_DISTANCE)
            throw ClientError("move state exceeds the normal client packet distance limit");
        if (rotation >= 72)
            throw ClientError("move rotation must be a 5-degree wire value in [0, 71]");
        send_move(
            FUNC_MOVE,
            0,
            packet_x,
            packet_y,
            static_cast<uint8_t>(rotation)
        );
        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            player_x_ = actual_x;
            player_y_ = actual_y;
            if (view_.player_received)
            {
                view_.player_x = actual_x;
                view_.player_y = actual_y;
                view_.player_rotation = static_cast<uint8_t>(rotation);
                view_.player_position_source = "client_motion_model";
            }
        }
        return action_json("move_state");
    }
    std::string select_target(uint32_t vid)
    {
        trace_intent("select_target");
        require_world();
        if (!vid)
            throw ClientError("target VID must be positive");
        const TargetPacket target = {HEADER_CG_TARGET, vid};
        game_->send_encrypted(&target, sizeof(target));
        native_trace().packet("outgoing", HEADER_CG_TARGET, "target", sizeof(target));
        target_vid_ = vid;
        return action_json("select_target");
    }

    std::string attack(uint32_t vid, int32_t target_x, int32_t target_y)
    {
        trace_intent("attack");
        require_world();
        if (!vid)
            throw ClientError("target VID must be positive");
        if (!attack_crc_.configured())
            throw ClientError(
                "attack CRC is not configured; set M2_ATTACK_CRC_MODE=zero or "
                "M2_ATTACK_CRC_PROC and M2_ATTACK_CRC_FILE"
            );
        if (target_vid_ != vid)
        {
            const TargetPacket target = {HEADER_CG_TARGET, vid};
            game_->send_encrypted(&target, sizeof(target));
            native_trace().packet("outgoing", HEADER_CG_TARGET, "target", sizeof(target));
            target_vid_ = vid;
        }
        const uint8_t rotation = rotation_to(target_x, target_y);
        send_move(FUNC_ATTACK, 0, player_x_, player_y_, rotation);
        const m2::AttackCrcPair crc = attack_crc_.next_pair();
        const AttackPacket attack = {
            HEADER_CG_ATTACK,
            0,
            vid,
            crc.process_piece,
            crc.file_piece,
        };
        game_->send_encrypted(&attack, sizeof(attack));
        native_trace().packet("outgoing", HEADER_CG_ATTACK, "attack", sizeof(attack));
        native_trace().attack_action(
            0,
            vid,
            target_x,
            target_y,
            crc.process_piece,
            crc.file_piece
        );
        return action_json("attack");
    }

    std::string combo_state(uint32_t motion_index, uint32_t rotation)
    {
        trace_intent("combo_state");
        require_world();
        if (motion_index > 254)
            throw ClientError("combo motion index must fit the packet argument byte");
        if (rotation >= 72)
            throw ClientError("combo rotation must be a 5-degree wire value in [0, 71]");
        send_move(
            FUNC_COMBO,
            static_cast<uint8_t>(motion_index),
            player_x_,
            player_y_,
            static_cast<uint8_t>(rotation)
        );
        return action_json("combo_state");
    }

    std::string attack_victims(const std::vector<uint32_t> &victim_vids)
    {
        trace_intent("attack_victims");
        require_world();
        if (victim_vids.empty())
            throw ClientError("attack_victims requires at least one victim VID");
        if (victim_vids.size() > 16)
            throw ClientError("attack_victims exceeds the client per-swing victim limit");
        if (!attack_crc_.configured())
            throw ClientError(
                "attack CRC is not configured; set M2_ATTACK_CRC_MODE=zero or "
                "M2_ATTACK_CRC_PROC and M2_ATTACK_CRC_FILE"
            );
        for (uint32_t victim_vid : victim_vids)
        {
            if (!victim_vid)
                throw ClientError("attack victim VID must be positive");
            const m2::AttackCrcPair crc = attack_crc_.next_pair();
            const AttackPacket attack = {
                HEADER_CG_ATTACK,
                0,
                victim_vid,
                crc.process_piece,
                crc.file_piece,
            };
            game_->send_encrypted(&attack, sizeof(attack));
            native_trace().packet("outgoing", HEADER_CG_ATTACK, "attack", sizeof(attack));
            native_trace().attack_action(
                0,
                victim_vid,
                player_x_,
                player_y_,
                crc.process_piece,
                crc.file_piece
            );
        }
        return action_json("attack_victims");
    }

    std::string sync_victims(const std::vector<std::array<int32_t, 3>> &elements)
    {
        trace_intent("sync_victims");
        require_world();
        if (elements.empty())
            throw ClientError("sync_victims requires at least one element");
        if (elements.size() > 16)
            throw ClientError("sync_victims exceeds the per-flush victim limit");
        const size_t payload_size =
            sizeof(TPacketCGSyncPosition) +
            sizeof(TPacketCGSyncPositionElement) * elements.size();
        std::vector<uint8_t> packet(payload_size);
        TPacketCGSyncPosition header{};
        header.bHeader = HEADER_CG_SYNC_POSITION;
        header.wSize = static_cast<uint16_t>(payload_size);
        std::memcpy(packet.data(), &header, sizeof(header));
        for (size_t index = 0; index < elements.size(); ++index)
        {
            TPacketCGSyncPositionElement element{};
            element.dwVID = static_cast<uint32_t>(elements[index][0]);
            element.lX = elements[index][1];
            element.lY = elements[index][2];
            std::memcpy(packet.data() + sizeof(header) + index * sizeof(element), &element, sizeof(element));
        }
        game_->send_encrypted(packet.data(), packet.size());
        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            for (const auto &element : elements)
            {
                const uint32_t vid = static_cast<uint32_t>(element[0]);
                auto actor = view_.actors.find(vid);
                if (actor != view_.actors.end())
                {
                    actor->second.x = element[1];
                    actor->second.y = element[2];
                }
            }
        }
        native_trace().packet("outgoing", HEADER_CG_SYNC_POSITION, "sync_position", packet.size());
        return action_json("sync_victims");
    }

    std::string pickup(uint32_t vid)
    {
        trace_intent("pickup");
        require_world();
        if (!vid)
            throw ClientError("item VID must be positive");
        const ItemPickupPacket packet = {HEADER_CG_ITEM_PICKUP, vid};
        game_->send_encrypted(&packet, sizeof(packet));
        native_trace().packet("outgoing", HEADER_CG_ITEM_PICKUP, "item_pickup", sizeof(packet));
        return action_json("pickup");
    }

    std::string npc_click(uint32_t vid)
    {
        trace_intent("npc_click");
        require_world();
        if (!vid)
            throw ClientError("NPC VID must be positive");
        TPacketCGOnClick packet{HEADER_CG_ON_CLICK, vid};
        game_->send_encrypted(&packet, sizeof(packet));
        native_trace().packet("outgoing", HEADER_CG_ON_CLICK, "npc_click", sizeof(packet));
        return action_json("npc_click");
    }

    std::string use_item(uint32_t slot)
    {
        trace_intent("use_item");
        require_world();
        if (slot >= INVENTORY_SLOT_COUNT)
            throw ClientError("inventory slot is unavailable");
        ItemUsePacket packet{};
        packet.header = HEADER_CG_ITEM_USE;
        packet.Cell.window_type = INVENTORY;
        packet.Cell.cell = static_cast<uint16_t>(slot);
        game_->send_encrypted(&packet, sizeof(packet));
        native_trace().packet("outgoing", HEADER_CG_ITEM_USE, "item_use", sizeof(packet));
        return action_json("use_item");
    }
    // Private native line protocol: one exact HEADER_CG_ITEM_MOVE through the
    // normal encrypted client send path.  Semantic windows are converted to
    // wire TItemPos here and nowhere else; equipment cells arrive normalized
    // 0..31 and map onto the shared-namespace wear cells 90..121.
    std::string move_item(
        const std::string &source_window,
        uint32_t source_cell,
        const std::string &destination_window,
        uint32_t destination_cell,
        uint32_t quantity
    )
    {
        trace_intent("move_item");
        require_world();
        const ItemPosition source = wire_item_position(source_window, source_cell);
        const ItemPosition destination = wire_item_position(destination_window, destination_cell);
        if (quantity < 1 || quantity > ITEM_MAX_COUNT)
            throw ClientError("item move quantity must be between 1 and 200");
        if (same_item_position(source, destination))
            throw ClientError("item move source and destination are the same position");
        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            const auto existing = view_.items.find(item_key(source));
            if (existing == view_.items.end() || existing->second.count == 0)
                throw ClientError("item move source cell has no visible item");
            if (quantity > existing->second.count)
                throw ClientError("item move quantity exceeds the visible stack count");
        }
        ItemMovePacket packet{};
        packet.header = HEADER_CG_ITEM_MOVE;
        packet.Cell = source;
        packet.CellTo = destination;
        packet.count = static_cast<uint8_t>(quantity);
        game_->send_encrypted(&packet, sizeof(packet));
        native_trace().packet("outgoing", HEADER_CG_ITEM_MOVE, "item_move", sizeof(packet));
        native_trace().item_move_action(
            source_window,
            source_cell,
            destination_window,
            destination_cell,
            quantity
        );
        return std::string("{\"ok\":true,\"action\":{\"name\":\"move_item\","
            "\"sent\":true,\"transport\":\"client-protocol-unverified\"},"
            "\"packet_summary\":{\"name\":\"item_move\",\"header\":")
            + std::to_string(static_cast<unsigned>(HEADER_CG_ITEM_MOVE))
            + ",\"wire_bytes\":" + std::to_string(sizeof(ItemMovePacket)) + "}}";
    }

    std::string revive()
    {
        trace_intent("revive");
        require_world();
        send_chat("/restart_here");
        return action_json("revive");
    }

    std::string ride()
    {
        trace_intent("ride");
        require_world();
        send_chat("/ride");
        return action_json("ride");
    }

    std::string stop()
    {
        trace_intent("stop");
        require_world();
        send_move(FUNC_WAIT, 0, player_x_, player_y_, 0);
        return action_json("stop");
    }


private:
    void require_world() const
    {
        if (!game_ || !in_world_ || !observation_valid_ || !draining_)
            throw ClientError("client packet session is unavailable");
    }

    // Semantic window/cell to exact wire TItemPos conversion.  Equipment
    // cells 0..31 map onto the shared inventory/equipment namespace wear
    // cells 90..121; dragon-soul uses its own window; belt keeps its exact
    // absolute cells 152..167.
    static ItemPosition wire_item_position(const std::string &window, uint32_t cell)
    {
        if (window == "inventory")
        {
            if (cell < INVENTORY_MAX_NUM)
                return ItemPosition(INVENTORY, static_cast<uint16_t>(cell));
        }
        else if (window == "equipment")
        {
            if (cell < WEAR_MAX_NUM)
                return ItemPosition(
                    INVENTORY,
                    static_cast<uint16_t>(INVENTORY_MAX_NUM + cell)
                );
        }
        else if (window == "dragon_soul")
        {
            if (cell < static_cast<uint32_t>(DRAGON_SOUL_INVENTORY_MAX_NUM))
                return ItemPosition(DRAGON_SOUL_INVENTORY, static_cast<uint16_t>(cell));
        }
        else if (window == "belt")
        {
            if (
                cell >= static_cast<uint32_t>(BELT_INVENTORY_SLOT_START) &&
                cell < static_cast<uint32_t>(INVENTORY_AND_EQUIP_SLOT_MAX)
            )
                return ItemPosition(INVENTORY, static_cast<uint16_t>(cell));
        }
        else
            throw ClientError("unknown item window " + window);
        throw ClientError("item cell " + std::to_string(cell) +
            " is outside window " + window);
    }

    // Mirrors TItemPos::IsSamePosition: the shared inventory/equipment
    // namespace makes an inventory and an equipment coordinate identical when
    // their absolute cells match.
    static bool same_item_position(const ItemPosition &left, const ItemPosition &right)
    {
        if (left.window_type == right.window_type && left.cell == right.cell)
            return true;
        const bool left_shared =
            left.window_type == INVENTORY || left.window_type == EQUIPMENT;
        const bool right_shared =
            right.window_type == INVENTORY || right.window_type == EQUIPMENT;
        return left_shared && right_shared && left.cell == right.cell;
    }

    uint32_t client_time() const
    {
        if (!game_)
            throw ClientError("Metin2 game session is unavailable");
        return game_->server_time();
    }

    static const char *actor_kind(uint8_t type)
    {
        switch (type)
        {
            case CHAR_TYPE_MONSTER: return "monster";
            case CHAR_TYPE_NPC: return "npc";
            case CHAR_TYPE_STONE: return "stone";
            case CHAR_TYPE_WARP: return "warp";
            case CHAR_TYPE_DOOR: return "door";
            case CHAR_TYPE_BUILDING: return "building";
            case CHAR_TYPE_HORSE: return "horse";
            case CHAR_TYPE_GOTO: return "goto";
            default: return "character";
        }
    }

    static bool fixed_frame(const IncomingFrame &frame, size_t size)
    {
        return frame.bytes.size() == size;
    }

    void apply_frame(const IncomingFrame &frame)
    {
        if (frame.bytes.empty())
            return;
        native_trace().packet(
            "incoming",
            frame.spec->header,
            frame.spec->name,
            frame.bytes.size()
        );

        std::lock_guard<std::mutex> lock(view_mutex_);
        ++view_.sequence;
        const uint8_t header = frame.bytes[0];

        if (header == HEADER_GC_PHASE && fixed_frame(frame, sizeof(TPacketGCPhase)))
        {
            TPacketGCPhase packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.phase = packet.phase;
            if (packet.phase == PHASE_CLOSE)
            {
                view_.actors.clear();
                view_.items.clear();
                view_.ground_items.clear();
                view_.affects.clear();
                view_.shop.clear();
            }
            return;
        }

        if (
            (header == HEADER_GC_MAIN_CHARACTER || header == HEADER_GC_MAIN_CHARACTER_OLD) &&
            fixed_frame(frame, sizeof(TPacketGCMainCharacter))
        )
        {
            TPacketGCMainCharacter packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.player_received = true;
            view_.player_vid = packet.dwVID;
            view_.player_name = fixed_string(packet.szName, sizeof(packet.szName));
            view_.player_race = packet.wRaceNum;
            view_.player_empire = packet.empire;
            view_.player_x = packet.lx;
            view_.player_y = packet.ly;
            view_.player_z = packet.lz;
            view_.player_skill_group = packet.skill_group;
            view_.actors.erase(packet.dwVID);
            player_x_ = packet.lx;
            player_y_ = packet.ly;
            return;
        }
        if (header == HEADER_GC_MAIN_CHARACTER3_BGM && fixed_frame(frame, sizeof(TPacketGCMainCharacter3_BGM)))
        {
            TPacketGCMainCharacter3_BGM packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.player_received = true;
            view_.player_vid = packet.dwVID;
            view_.player_name = fixed_string(packet.szChrName, sizeof(packet.szChrName));
            view_.player_race = packet.wRaceNum;
            view_.player_empire = packet.empire;
            view_.player_x = packet.lx;
            view_.player_y = packet.ly;
            view_.player_z = packet.lz;
            view_.player_skill_group = packet.skill_group;
            view_.actors.erase(packet.dwVID);
            player_x_ = packet.lx;
            player_y_ = packet.ly;
            return;
        }

        if (header == HEADER_GC_MAIN_CHARACTER4_BGM_VOL && fixed_frame(frame, sizeof(TPacketGCMainCharacter4_BGM_VOL)))
        {
            TPacketGCMainCharacter4_BGM_VOL packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.player_received = true;
            view_.player_vid = packet.dwVID;
            view_.player_name = fixed_string(packet.szChrName, sizeof(packet.szChrName));
            view_.player_race = packet.wRaceNum;
            view_.player_empire = packet.empire;
            view_.player_x = packet.lx;
            view_.player_y = packet.ly;
            view_.player_z = packet.lz;
            view_.player_skill_group = packet.skill_group;
            view_.actors.erase(packet.dwVID);
            player_x_ = packet.lx;
            player_y_ = packet.ly;
            return;
        }

        if (header == HEADER_GC_CHARACTER_POINTS && fixed_frame(frame, sizeof(TPacketGCPoints)))
        {
            TPacketGCPoints packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            for (size_t index = 0; index < view_.points.size(); ++index)
                view_.points[index] = packet.points[index];
            view_.points_received = true;
            return;
        }

        if (
            header == HEADER_GC_CHARACTER_POINT_CHANGE &&
            fixed_frame(frame, sizeof(TPacketGCPointChange))
        )
        {
            TPacketGCPointChange packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.type < view_.points.size())
            {
                view_.points[packet.type] = static_cast<int32_t>(packet.value);
                view_.points_received = true;
            }
            return;
        }

        if (header == HEADER_GC_CHARACTER_ADD && fixed_frame(frame, sizeof(TPacketGCCharacterAdd)))
        {
            TPacketGCCharacterAdd packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            ClientActor &actor = view_.actors[packet.dwVID];
            actor.vid = packet.dwVID;
            actor.kind = actor_kind(packet.bType);
            actor.race = packet.wRaceNum;
            actor.x = packet.x;
            actor.y = packet.y;
            actor.z = packet.z;
            actor.rotation = static_cast<uint8_t>(packet.angle);
            actor.dead = (packet.bStateFlag & ADD_CHARACTER_STATE_DEAD) != 0;
            if (packet.dwVID == view_.player_vid)
            {
                view_.player_x = packet.x;
                view_.player_y = packet.y;
                view_.player_z = packet.z;
                view_.player_rotation = actor.rotation;
                view_.player_position_source = "server_packet";
                view_.actors.erase(packet.dwVID);
                player_x_ = packet.x;
                player_y_ = packet.y;
            }
            return;
        }

        if (
            header == HEADER_GC_CHAR_ADDITIONAL_INFO &&
            fixed_frame(frame, sizeof(TPacketGCCharacterAdditionalInfo))
        )
        {
            TPacketGCCharacterAdditionalInfo packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.dwVID == view_.player_vid)
            {
                view_.player_received = true;
                view_.player_name = fixed_string(packet.name, sizeof(packet.name));
                view_.player_mount_vnum = packet.dwMountVnum;
                return;
            }
            ClientActor &actor = view_.actors[packet.dwVID];
            actor.vid = packet.dwVID;
            actor.name = fixed_string(packet.name, sizeof(packet.name));
            actor.level = static_cast<int32_t>(packet.dwLevel);
            actor.mount_vnum = packet.dwMountVnum;
            return;
        }

        if (
            (header == HEADER_GC_CHARACTER_UPDATE || header == HEADER_GC_CHARACTER_UPDATE_NEW) &&
            fixed_frame(frame, sizeof(TPacketGCCharacterUpdate))
        )
        {
            TPacketGCCharacterUpdate packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.dwVID == view_.player_vid)
                view_.player_mount_vnum = packet.dwMountVnum;
            else
            {
                ClientActor &actor = view_.actors[packet.dwVID];
                actor.vid = packet.dwVID;
                actor.mount_vnum = packet.dwMountVnum;
            }
            return;
        }

        if (header == HEADER_GC_CHARACTER_DEL && fixed_frame(frame, sizeof(TPacketGCCharacterDelete)))
        {
            TPacketGCCharacterDelete packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.actors.erase(packet.id);
            if (packet.id == view_.player_vid)
                view_.player_received = false;
            return;
        }

        if (header == HEADER_GC_MOVE && fixed_frame(frame, sizeof(TPacketGCMove)))
        {
            TPacketGCMove packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.dwVID == view_.player_vid)
            {
                view_.player_x = packet.lX;
                view_.player_y = packet.lY;
                view_.player_rotation = packet.bRot;
                view_.player_position_source = "server_packet";
                player_x_ = packet.lX;
                player_y_ = packet.lY;
            }
            else
            {
                ClientActor &actor = view_.actors[packet.dwVID];
                actor.vid = packet.dwVID;
                actor.x = packet.lX;
                actor.y = packet.lY;
                actor.rotation = packet.bRot;
                actor.dead = false;
            }
            return;
        }

        if (header == HEADER_GC_SYNC_POSITION && frame.bytes.size() >= sizeof(TPacketGCSyncPosition))
        {
            TPacketGCSyncPosition packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.wSize != frame.bytes.size())
                return;
            const size_t offset = sizeof(packet);
            const size_t count = (frame.bytes.size() - offset) / sizeof(TPacketGCSyncPositionElement);
            for (size_t index = 0; index < count; ++index)
            {
                TPacketGCSyncPositionElement element{};
                std::memcpy(
                    &element,
                    frame.bytes.data() + offset + index * sizeof(element),
                    sizeof(element)
                );
                if (element.dwVID == view_.player_vid)
                {
                    view_.player_x = element.lX;
                    view_.player_y = element.lY;
                    view_.player_position_source = "server_packet";
                    player_x_ = element.lX;
                    player_y_ = element.lY;
                }
                else
                {
                    ClientActor &actor = view_.actors[element.dwVID];
                    actor.vid = element.dwVID;
                    actor.x = element.lX;
                    actor.y = element.lY;
                }
            }
            return;
        }

        if (header == HEADER_GC_WARP && fixed_frame(frame, sizeof(TPacketGCWarp)))
        {
            TPacketGCWarp packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.player_x = packet.lX;
            view_.player_y = packet.lY;
            view_.actors.clear();
            view_.ground_items.clear();
            ++view_.map_generation;
            player_x_ = packet.lX;
            player_y_ = packet.lY;
            return;
        }

        if (header == HEADER_GC_DEAD && fixed_frame(frame, sizeof(TPacketGCDead)))
        {
            TPacketGCDead packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.vid == view_.player_vid)
            {
                view_.points[POINT_HP] = 0;
                view_.points_received = true;
            }
            else
            {
                ClientActor &actor = view_.actors[packet.vid];
                actor.vid = packet.vid;
                actor.dead = true;
            }
            return;
        }

        if (header == HEADER_GC_TARGET && fixed_frame(frame, sizeof(TPacketGCTarget)))
        {
            TPacketGCTarget packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            ClientActor &actor = view_.actors[packet.dwVID];
            actor.vid = packet.dwVID;
            actor.hp_percent = packet.bHPPercent;
            if (packet.bHPPercent == 0)
                actor.dead = true;
            return;
        }

        if (header == HEADER_GC_OWNERSHIP && fixed_frame(frame, sizeof(TPacketGCOwnership)))
        {
            TPacketGCOwnership packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            ClientActor &actor = view_.actors[packet.dwVictimVID];
            actor.vid = packet.dwVictimVID;
            actor.owner_vid = packet.dwOwnerVID;
            return;
        }

        if (header == HEADER_GC_ITEM_SET && fixed_frame(frame, sizeof(TPacketGCItemSet)))
        {
            TPacketGCItemSet packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.count > ITEM_MAX_COUNT)
                return;
            ClientInventoryItem record;
            record.window = canonical_item_window(packet.Cell.window_type);
            record.cell = canonical_item_cell(packet.Cell.window_type, packet.Cell.cell);
            record.vnum = packet.vnum;
            record.count = packet.count;
            record.flags = packet.flags;
            record.anti_flags = packet.anti_flags;
            record.highlight = packet.highlight;
            for (size_t index = 0; index < record.sockets.size(); ++index)
                record.sockets[index] = static_cast<int32_t>(packet.alSockets[index]);
            for (size_t index = 0; index < record.attributes.size(); ++index)
            {
                record.attributes[index].type = packet.aAttr[index].bType;
                record.attributes[index].value = packet.aAttr[index].sValue;
            }
            if (record.count == 0)
                view_.items.erase(item_key(packet.Cell));
            else
                view_.items[item_key(packet.Cell)] = std::move(record);
            native_trace().item_observation(
                "item_set",
                packet.Cell.window_type,
                packet.Cell.cell,
                packet.vnum,
                packet.count
            );
            return;
        }

        if (header == HEADER_GC_ITEM_UPDATE && fixed_frame(frame, sizeof(TPacketGCItemUpdate)))
        {
            TPacketGCItemUpdate packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            if (packet.count > ITEM_MAX_COUNT)
                return;
            const auto existing = view_.items.find(item_key(packet.Cell));
            if (existing == view_.items.end())
                return;
            native_trace().item_observation(
                "item_update",
                packet.Cell.window_type,
                packet.Cell.cell,
                existing->second.vnum,
                packet.count
            );
            if (packet.count == 0)
            {
                view_.items.erase(existing);
                return;
            }
            ClientInventoryItem &item = existing->second;
            item.count = packet.count;
            for (size_t index = 0; index < item.sockets.size(); ++index)
                item.sockets[index] = static_cast<int32_t>(packet.alSockets[index]);
            for (size_t index = 0; index < item.attributes.size(); ++index)
            {
                item.attributes[index].type = packet.aAttr[index].bType;
                item.attributes[index].value = packet.aAttr[index].sValue;
            }
            return;
        }

        // The r40250 server emits HEADER_GC_ITEM_DEL as the deprecated
        // TPacketGCItemDelDeprecated shape (char_item.cpp); the registry above
        // frames exactly that size so parsing cannot desynchronize.
        if (header == HEADER_GC_ITEM_DEL && fixed_frame(frame, sizeof(ItemDeletePacket)))
        {
            ItemDeletePacket packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            native_trace().item_observation(
                "item_delete",
                packet.Cell.window_type,
                packet.Cell.cell,
                packet.vnum,
                packet.count
            );
            view_.items.erase(item_key(packet.Cell));
            return;
        }

        if (
            header == HEADER_GC_ITEM_GROUND_ADD &&
            fixed_frame(frame, sizeof(TPacketGCItemGroundAdd))
        )
        {
            TPacketGCItemGroundAdd packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.ground_items[packet.dwVID] = {
                packet.dwVID,
                packet.dwVnum,
                1,
                packet.x,
                packet.y,
                packet.z,
                {},
            };
            return;
        }

        if (
            header == HEADER_GC_ITEM_GROUND_DEL &&
            fixed_frame(frame, sizeof(TPacketGCItemGroundDel))
        )
        {
            TPacketGCItemGroundDel packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            view_.ground_items.erase(packet.dwVID);
            return;
        }

        if (header == HEADER_GC_AFFECT_ADD && fixed_frame(frame, sizeof(TPacketGCAffectAdd)))
        {
            TPacketGCAffectAdd packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            ClientAffect &affect = view_.affects[{packet.elem.dwType, packet.elem.bApplyOn}];
            affect.type = packet.elem.dwType;
            affect.apply_on = packet.elem.bApplyOn;
            affect.apply_value = static_cast<int32_t>(packet.elem.lApplyValue);
            affect.flag = packet.elem.dwFlag;
            affect.duration = static_cast<int32_t>(packet.elem.lDuration);
            affect.sp_cost = static_cast<int32_t>(packet.elem.lSPCost);
            return;
        }

        if (header == HEADER_GC_AFFECT_REMOVE && fixed_frame(frame, sizeof(TPacketGCAffectRemove)))
        {
            TPacketGCAffectRemove packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            // Unknown or stale removes are no-ops: only observed transitions
            // change the collection.
            view_.affects.erase({packet.dwType, packet.bApplyOn});
            return;
        }

        if (header == HEADER_GC_SHOP && frame.bytes.size() >= 5)
        {
            // Sized packet: [header][u16 size][subheader][body...].  Town
            // shops always send the classic START with a fixed 40-entry
            // array; empty slots carry vnum 0 and are dropped here.
            const uint8_t subheader = frame.bytes[3];
            const uint8_t *body = frame.bytes.data() + 4;
            const size_t body_size = frame.bytes.size() - 4;
            if (subheader == SHOP_SUBHEADER_GC_START && body_size >= sizeof(uint32_t))
            {
                ClientShop shop;
                shop.open = true;
                std::memcpy(&shop.owner_vid, body, sizeof(shop.owner_vid));
                const size_t entry_size = sizeof(packet_shop_item);
                size_t offset = sizeof(shop.owner_vid);
                while (
                    offset + entry_size <= body_size &&
                    shop.items.size() < SHOP_HOST_ITEM_MAX_NUM
                )
                {
                    packet_shop_item item{};
                    std::memcpy(&item, body + offset, entry_size);
                    offset += entry_size;
                    if (item.vnum == 0)
                        break;
                    shop.items.push_back(ClientShopItem{
                        item.vnum, item.price, item.count, item.display_pos});
                }
                view_.shop = std::move(shop);
                return;
            }
            if (subheader == SHOP_SUBHEADER_GC_END)
            {
                view_.shop.clear();
                return;
            }
            // UPDATE_ITEM / UPDATE_PRICE / typed failures refine the slice-2
            // transaction flow; slice 1 keeps the advertised offer only.
            return;
        }

        if (
            header == HEADER_GC_ITEM_OWNERSHIP &&
            fixed_frame(frame, sizeof(TPacketGCItemOwnership))
        )
        {
            TPacketGCItemOwnership packet{};
            std::memcpy(&packet, frame.bytes.data(), sizeof(packet));
            ClientGroundItem &item = view_.ground_items[packet.dwVID];
            item.vid = packet.dwVID;
            item.owner = fixed_string(packet.szName, sizeof(packet.szName));
        }
    }

    std::string player_view_json() const
    {
        std::lock_guard<std::mutex> lock(view_mutex_);
        std::ostringstream out;
        out << "{\"ok\":true,\"view_source\":\"client_packets\""
            << ",\"phase\":" << static_cast<unsigned>(view_.phase)
            << ",\"sequence\":" << view_.sequence
            << ",\"map_generation\":" << view_.map_generation
            << ",\"player\":";
        if (!view_.player_received)
            out << "null";
        else
        {
            const auto point = [this](size_t index) -> int32_t {
                return view_.points_received ? view_.points[index] : 0;
            };
            out << "{\"vid\":" << view_.player_vid
                << ",\"name\":" << json_string(view_.player_name)
                << ",\"race\":" << view_.player_race
                << ",\"empire\":" << static_cast<unsigned>(view_.player_empire)
                << ",\"x\":" << view_.player_x
                << ",\"y\":" << view_.player_y
                << ",\"z\":" << view_.player_z
                << ",\"rotation\":" << static_cast<unsigned>(view_.player_rotation)
                << ",\"position_source\":" << json_string(view_.player_position_source)
                << ",\"skill_group\":" << static_cast<unsigned>(view_.player_skill_group)
                << ",\"level\":" << point(POINT_LEVEL)
                << ",\"exp\":" << point(POINT_EXP)
                << ",\"next_exp\":" << point(POINT_NEXT_EXP)
                << ",\"hp\":" << point(POINT_HP)
                << ",\"max_hp\":" << point(POINT_MAX_HP)
                << ",\"sp\":" << point(POINT_SP)
                << ",\"max_sp\":" << point(POINT_MAX_SP)
                << ",\"move_speed\":" << point(POINT_MOV_SPEED)
                << ",\"attack_speed\":" << point(POINT_ATT_SPEED)
                << ",\"gold\":" << point(POINT_GOLD)
                << ",\"mount_vnum\":" << view_.player_mount_vnum
                << ",\"hp_recovery\":" << point(POINT_HP_RECOVERY)
                << ",\"sp_recovery\":" << point(POINT_SP_RECOVERY)
                << ",\"dead\":" << (point(POINT_HP) <= 0 ? "true" : "false")
                << '}';
        }

        out << ",\"entities\":[";
        bool first = true;
        for (const auto &entry : view_.actors)
        {
            const ClientActor &actor = entry.second;
            if (!first)
                out << ',';
            first = false;
            out << "{\"vid\":" << actor.vid
                << ",\"name\":" << json_string(actor.name)
                << ",\"kind\":" << json_string(actor.kind)
                << ",\"race\":" << actor.race
                << ",\"level\":" << actor.level
                << ",\"x\":" << actor.x
                << ",\"y\":" << actor.y
                << ",\"z\":" << actor.z
                << ",\"rotation\":" << static_cast<unsigned>(actor.rotation)
                << ",\"dead\":" << (actor.dead ? "true" : "false")
                << ",\"mount_vnum\":" << actor.mount_vnum;
            if (actor.hp_percent >= 0)
                out << ",\"hp_percent\":" << actor.hp_percent;
            if (actor.owner_vid != 0)
                out << ",\"owner_vid\":" << actor.owner_vid;
            if (view_.player_received)
            {
                const double dx = static_cast<double>(view_.player_x) - actor.x;
                const double dy = static_cast<double>(view_.player_y) - actor.y;
                out << ",\"distance\":" << static_cast<int32_t>(std::hypot(dx, dy));
            }
            out << '}';
        }
        out << ']';

        out << ",\"ground_items\":[";
        first = true;
        for (const auto &entry : view_.ground_items)
        {
            const ClientGroundItem &item = entry.second;
            if (!first)
                out << ',';
            first = false;
            out << "{\"vid\":" << item.vid
                << ",\"vnum\":" << item.vnum
                << ",\"count\":" << static_cast<unsigned>(item.count)
                << ",\"x\":" << item.x
                << ",\"y\":" << item.y
                << ",\"z\":" << item.z;
            if (!item.owner.empty())
                out << ",\"owner\":" << json_string(item.owner);
            if (view_.player_received)
            {
                const double dx = static_cast<double>(view_.player_x) - item.x;
                const double dy = static_cast<double>(view_.player_y) - item.y;
                out << ",\"distance\":" << static_cast<int32_t>(std::hypot(dx, dy));
            }
            out << '}';
        }
        out << ']';

        out << ",\"inventory\":[";
        first = true;
        for (const auto &entry : view_.items)
        {
            const ClientInventoryItem &item = entry.second;
            const ItemLocation location = semantic_item_location(item.window, item.cell);
            if (location.window == "equipment")
                continue;
            if (!first)
                out << ',';
            first = false;
            emit_item_record(out, item, location);
        }
        out << "],\"equipment\":[";
        first = true;
        for (const auto &entry : view_.items)
        {
            const ClientInventoryItem &item = entry.second;
            const ItemLocation location = semantic_item_location(item.window, item.cell);
            if (location.window != "equipment")
                continue;
            if (!first)
                out << ',';
            first = false;
            emit_item_record(out, item, location);
        }
        out << "],\"affects\":[";
        first = true;
        for (const auto &entry : view_.affects)
        {
            const ClientAffect &affect = entry.second;
            if (!first)
                out << ',';
            first = false;
            out << "{\"type\":" << affect.type
                << ",\"apply_on\":" << static_cast<unsigned>(affect.apply_on)
                << ",\"apply_value\":" << affect.apply_value
                << ",\"flag\":" << affect.flag
                << ",\"duration\":" << affect.duration
                << ",\"sp_cost\":" << affect.sp_cost
                << '}';
        }
        out << "],\"shop\":";
        if (!view_.shop.open)
            out << "null";
        else
        {
            out << "{\"owner_vid\":" << view_.shop.owner_vid << ",\"items\":[";
            bool shop_first = true;
            for (const auto &item : view_.shop.items)
            {
                if (!shop_first)
                    out << ',';
                shop_first = false;
                out << "{\"vnum\":" << item.vnum
                    << ",\"price\":" << item.price
                    << ",\"count\":" << static_cast<unsigned>(item.count)
                    << ",\"display_pos\":" << static_cast<unsigned>(item.display_pos)
                    << '}';
            }
            out << "]}";
        }
        out << "}";
        return out.str();
    }

    static void emit_item_record(
        std::ostringstream &out,
        const ClientInventoryItem &item,
        const ItemLocation &location
    )
    {
        out << "{\"window\":" << json_string(location.window)
            << ",\"cell\":" << location.cell
            << ",\"vnum\":" << item.vnum
            << ",\"count\":" << static_cast<unsigned>(item.count)
            << ",\"sockets\":[";
        for (size_t index = 0; index < item.sockets.size(); ++index)
        {
            if (index)
                out << ',';
            out << item.sockets[index];
        }
        out << "],\"attributes\":[";
        for (size_t index = 0; index < item.attributes.size(); ++index)
        {
            if (index)
                out << ',';
            out << "{\"type\":" << static_cast<unsigned>(item.attributes[index].type)
                << ",\"value\":" << item.attributes[index].value << '}';
        }
        out << "],\"flags\":{\"item\":" << item.flags
            << ",\"anti\":" << item.anti_flags
            << ",\"highlight\":" << (item.highlight ? "true" : "false") << '}'
            << ",\"equipped\":" << (location.equipped ? "true" : "false")
            << ",\"provenance\":\"client_packets\""
            << '}';
    }

    uint8_t rotation_to(int32_t x, int32_t y) const
    {
        const double dx = static_cast<double>(x) - player_x_;
        const double dy = static_cast<double>(y) - player_y_;
        const double distance = std::hypot(dx, dy);
        if (distance == 0.0)
            return 0;
        double cosine = dy / distance;
        if (cosine < -1.0)
            cosine = -1.0;
        else if (cosine > 1.0)
            cosine = 1.0;
        double degrees = std::acos(cosine) * 180.0 / 3.14159265358979323846;
        if (dx < 0.0)
            degrees = 360.0 - degrees;
        return static_cast<uint8_t>(static_cast<unsigned>(degrees / 5.0 + 0.5) % 72);
    }

    void send_move(
        uint8_t function,
        uint8_t argument,
        int32_t x,
        int32_t y,
        uint8_t rotation
    )
    {
        const MovePacket packet = {
            HEADER_CG_MOVE,
            function,
            argument,
            rotation,
            x,
            y,
            client_time(),
        };
        game_->send_encrypted(&packet, sizeof(packet));
        if (function == FUNC_MOVE)
        {
            std::lock_guard<std::mutex> lock(view_mutex_);
            player_x_ = x;
            player_y_ = y;
            if (view_.player_received)
            {
                view_.player_x = x;
                view_.player_y = y;
                view_.player_rotation = rotation;
                view_.player_position_source = "client_move_packet";
            }
        }
        native_trace().packet("outgoing", HEADER_CG_MOVE, "move", sizeof(packet));
        native_trace().move_action(function, argument, rotation, x, y);
    }

    void send_chat(const std::string &message)
    {
        if (message.empty() || message.size() > std::numeric_limits<uint16_t>::max() - sizeof(ChatPacket))
            throw ClientError("chat command exceeds the protocol limit");
        ChatPacket header{};
        header.header = HEADER_CG_CHAT;
        header.size = static_cast<uint16_t>(sizeof(header) + message.size());
        header.type = CHAT_TYPE_TALKING;
        std::vector<uint8_t> packet(sizeof(header) + message.size());
        std::memcpy(packet.data(), &header, sizeof(header));
        std::memcpy(packet.data() + sizeof(header), message.data(), message.size());
        game_->send_encrypted(packet.data(), packet.size());
        native_trace().packet("outgoing", HEADER_CG_CHAT, "chat", packet.size());
    }
    uint32_t read_auth_result(Wire &wire)
    {
        IncomingReader reader(wire);
        for (size_t count = 0; count < 1024 * 1024; ++count)
        {
            IncomingFrame frame = reader.next();
            if (frame.spec->header == HEADER_GC_PING)
            {
                const uint8_t pong = HEADER_CG_PONG;
                wire.send_encrypted(&pong, sizeof(pong));
                continue;
            }
            if (frame.spec->header == HEADER_GC_LOGIN_FAILURE)
            {
                throw ClientError(
                    "authentication failed: " +
                    fixed_string(
                        reinterpret_cast<const char *>(frame.bytes.data() + 1),
                        frame.bytes.size() - 1
                    )
                );
            }
            if (frame.spec->header != HEADER_GC_AUTH_SUCCESS || frame.bytes.size() != 6)
                throw ClientError("unexpected packet during authentication");
            if (frame.bytes[5] != 1)
                throw ClientError("authentication was rejected");
            uint32_t key = 0;
            std::memcpy(&key, frame.bytes.data() + 1, sizeof(key));
            if (key)
                return key;
            throw ClientError("authentication returned an empty login key");
        }
        throw ClientError("authentication response exceeded its limit");
    }

    void connect_game(int port)
    {
        if (game_)
            game_->close();
        game_ = std::make_unique<Wire>();
        game_->connect_to(host_, port, PHASE_LOGIN);
        connected_game_port_ = port;

        Login2Packet request{};
        request.header = HEADER_CG_LOGIN2;
        std::memcpy(request.login, login_.data(), login_.size());
        request.dwLoginKey = login_key_;
        std::memcpy(request.adwClientKey, client_key_, sizeof(client_key_));
        game_->send_encrypted(&request, sizeof(request));
        native_trace().packet("outgoing", HEADER_CG_LOGIN2, "login2", sizeof(request));
        read_character_list();
    }


    void read_character_list()
    {
        IncomingReader reader(*game_);
        IncomingFrame first = reader.next_non_ping();
        if (first.spec->header == HEADER_GC_LOGIN_FAILURE)
        {
            throw ClientError(
                "game login failed: " +
                fixed_string(
                    reinterpret_cast<const char *>(first.bytes.data() + 1),
                    first.bytes.size() - 1
                )
            );
        }
        if (first.spec->header != HEADER_GC_EMPIRE)
            throw ClientError("game login did not return an empire");

        const IncomingFrame phase = reader.next_non_ping();
        if (
            phase.spec->header != HEADER_GC_PHASE ||
            phase.bytes.size() != sizeof(TPacketGCPhase) ||
            phase.bytes[1] != PHASE_SELECT
        )
            throw ClientError("game server did not enter character selection");

        const IncomingFrame frame = reader.next_non_ping();
        if (
            frame.spec->header != HEADER_GC_LOGIN_SUCCESS_NEWSLOT ||
            frame.bytes.size() != sizeof(LoginSuccessPacket)
        )
            throw ClientError("game server did not return a character list");

        LoginSuccessPacket response{};
        std::memcpy(&response, frame.bytes.data(), sizeof(response));
        characters_.clear();
        for (size_t index = 0; index < PLAYER_COUNT; ++index)
        {
            const SimplePlayerPacket &player = response.players[index];
            characters_.push_back(Character{
                index,
                player.dwID,
                fixed_string(player.szName, sizeof(player.szName)),
                player.byJob,
                player.byLevel,
                player.dwPlayMinutes,
                player.x,
                player.y,
                player.wPort,
                player.skill_group,
            });
        }
    }
    void wait_for_phase(uint8_t expected)
    {
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(12);
        while (std::chrono::steady_clock::now() < deadline)
        {
            {
                std::lock_guard<std::mutex> lock(view_mutex_);
                if (view_.phase == expected)
                    return;
            }
            if (!draining_)
                break;
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        throw ClientError("Metin2 server did not enter the expected protocol phase");
    }


    void wait_for_initial_view()
    {
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(10);
        while (std::chrono::steady_clock::now() < deadline)
        {
            {
                std::lock_guard<std::mutex> lock(view_mutex_);
                if (view_.player_received && view_.points_received)
                    return;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        throw ClientError("game server did not provide an initial client PlayerView");
    }
    void start_drain()
    {
        if (draining_)
            return;
        draining_ = true;
        drain_thread_ = std::thread([this]() {
            uint8_t buffer[8192];
            auto last_pong = std::chrono::steady_clock::now() - std::chrono::seconds(3);
            m2::PacketFramer framer(incoming_packet_registry());
            try
            {
                while (draining_ && game_)
                {
                    const ssize_t received = game_->receive_encrypted_some(buffer, sizeof(buffer));
                    if (received <= 0)
                        break;
                    const std::vector<IncomingFrame> frames = framer.push(
                        buffer,
                        static_cast<size_t>(received)
                    );
                    for (const IncomingFrame &frame : frames)
                    {
                        apply_frame(frame);
                        if (frame.spec->header != HEADER_GC_PING)
                            continue;
                        const auto now = std::chrono::steady_clock::now();
                        if (now - last_pong <= std::chrono::seconds(2))
                            continue;
                        const uint8_t pong = HEADER_CG_PONG;
                        game_->send_encrypted(&pong, sizeof(pong));
                        native_trace().packet("outgoing", HEADER_CG_PONG, "pong", sizeof(pong));
                        last_pong = now;
                    }
                }
            }
            catch (const std::exception &error)
            {
                std::string message(error.what());
                if (message.size() > 128)
                {
                    message.resize(125);
                    message += "...";
                }
                native_trace().event(
                    "protocol_error",
                    std::string("{\"name\":") + json_string(message) + "}"
                );
            }
            catch (...)
            {
                native_trace().event("protocol_error", "{\"name\":\"unknown\"}");
            }
            observation_valid_ = false;
            draining_ = false;
        });
    }

    std::string host_;
    int auth_port_;
    int game_port_;
    int connected_game_port_;
    std::string login_;
    uint32_t login_key_;
    uint32_t client_key_[4]{};
    bool in_world_;
    std::atomic<int32_t> player_x_;
    std::atomic<int32_t> player_y_;
    std::atomic<bool> observation_valid_;
    uint32_t target_vid_;
    AttackCrcState attack_crc_;
    std::unique_ptr<Wire> game_;
    std::vector<Character> characters_;
    std::atomic<bool> draining_;
    std::thread drain_thread_;
    mutable std::mutex view_mutex_;
    PlayerView view_;
};

std::string characters_json(const std::vector<Character> &characters)
{
    std::ostringstream out;
    out << "{\"ok\":true,\"characters\":[";
    bool first = true;
    for (const Character &character : characters)
    {
        if (!first)
            out << ',';
        first = false;
        out << "{\"index\":" << character.index
            << ",\"id\":" << character.id
            << ",\"name\":" << json_string(character.name)
            << ",\"job\":" << static_cast<unsigned>(character.job)
            << ",\"level\":" << static_cast<unsigned>(character.level)
            << ",\"play_minutes\":" << character.play_minutes
            << ",\"x\":" << character.x
            << ",\"y\":" << character.y
            << ",\"port\":" << character.port
            << ",\"skill_group\":" << static_cast<unsigned>(character.skill_group)
            << '}';
    }
    out << "]}";
    return out.str();
}

std::string error_json(const std::string &message)
{
    return "{\"ok\":false,\"error\":{\"code\":\"client_error\",\"message\":" + json_string(message) + "}}";
}
}

int main()
{
    signal(SIGPIPE, SIG_IGN);
    HeadlessClient client;
    std::string line;
    while (std::getline(std::cin, line))
    {
        try
        {
            const std::vector<std::string> fields = split_tabs(line);
            if (fields.empty())
                throw ClientError("command is required");
            if (fields[0] == "create")
            {
                if (fields.size() != 6)
                    throw ClientError("create requires host, auth port, game port, login and password");
                client.create(fields[1], parse_port(fields[2]), parse_port(fields[3]), fields[4], fields[5]);
                std::cout << characters_json(client.characters()) << std::endl;
            }
            else if (fields[0] == "list")
            {
                if (fields.size() != 1)
                    throw ClientError("list takes no arguments");
                std::cout << characters_json(client.characters()) << std::endl;
            }
            else if (fields[0] == "select")
            {
                if (fields.size() != 2)
                    throw ClientError("select requires a character index");
                const int index = parse_port(fields[1]);
                if (index < 1 || index > static_cast<int>(PLAYER_COUNT))
                    throw ClientError("character index is unavailable");
                const Character selected = client.select(static_cast<size_t>(index - 1));
                std::cout << "{\"ok\":true,\"ready\":true,\"character\":" << json_string(selected.name)
                          << ",\"index\":" << selected.index << "}" << std::endl;
            }
            else if (fields[0] == "close")
            {
                if (fields.size() != 1)
                    throw ClientError("close takes no arguments");
                client.reset();
                std::cout << "{\"ok\":true,\"closed\":true}" << std::endl;
            }
            else if (fields[0] == "view")
            {
                if (fields.size() != 1)
                    throw ClientError("view takes no arguments");
                std::cout << client.player_view() << std::endl;
            }
            else if (fields[0] == "attack_status")
            {
                if (fields.size() != 1)
                    throw ClientError("attack_status takes no arguments");
                std::cout << client.attack_crc_status() << std::endl;
            }
            else if (fields[0] == "move_state")
            {
                if (fields.size() != 6)
                    throw ClientError("move_state requires packet x/y, actual x/y and rotation");
                std::cout << client.move_state(
                    parse_int32(fields[1], "packet x"),
                    parse_int32(fields[2], "packet y"),
                    parse_int32(fields[3], "actual x"),
                    parse_int32(fields[4], "actual y"),
                    parse_uint32(fields[5], "rotation")
                ) << std::endl;
            }
            else if (fields[0] == "select_target")
            {
                if (fields.size() != 2)
                    throw ClientError("select_target requires a target VID");
                std::cout << client.select_target(
                    parse_uint32(fields[1], "target VID")
                ) << std::endl;
            }
            else if (fields[0] == "attack")
            {
                if (fields.size() != 4)
                    throw ClientError("attack requires target VID, x and y");
                std::cout << client.attack(
                    parse_uint32(fields[1], "target VID"),
                    parse_int32(fields[2], "target x"),
                    parse_int32(fields[3], "target y")
                ) << std::endl;
            }
            else if (fields[0] == "combo_state")
            {
                if (fields.size() != 3)
                    throw ClientError("combo_state requires a motion index and rotation");
                std::cout << client.combo_state(
                    parse_uint32(fields[1], "motion index"),
                    parse_uint32(fields[2], "rotation")
                ) << std::endl;
            }
            else if (fields[0] == "attack_victims")
            {
                if (fields.size() < 2 || fields.size() > 17)
                    throw ClientError("attack_victims requires 1 to 16 victim VIDs");
                std::vector<uint32_t> victim_vids;
                victim_vids.reserve(fields.size() - 1);
                for (size_t index = 1; index < fields.size(); ++index)
                    victim_vids.push_back(parse_uint32(fields[index], "victim VID"));
                std::cout << client.attack_victims(victim_vids) << std::endl;
            }
            else if (fields[0] == "sync_victims")
            {
                const size_t count = fields.size() - 1;
                if (count == 0 || count % 3 != 0 || count / 3 > 16)
                    throw ClientError("sync_victims requires 1 to 16 VID,x,y triples");
                std::vector<std::array<int32_t, 3>> elements;
                elements.reserve(count / 3);
                for (size_t index = 1; index < fields.size(); index += 3)
                {
                    elements.push_back({
                        static_cast<int32_t>(parse_uint32(fields[index], "victim VID")),
                        parse_int32(fields[index + 1], "sync x"),
                        parse_int32(fields[index + 2], "sync y"),
                    });
                }
                std::cout << client.sync_victims(elements) << std::endl;
            }
            else if (fields[0] == "pickup")
            {
                if (fields.size() != 2)
                    throw ClientError("pickup requires an item VID");
                std::cout << client.pickup(parse_uint32(fields[1], "item VID")) << std::endl;
            }
            else if (fields[0] == "use_item")
            {
                if (fields.size() != 2)
                    throw ClientError("use_item requires an inventory slot");
                std::cout << client.use_item(parse_uint32(fields[1], "inventory slot")) << std::endl;
            }
            else if (fields[0] == "npc_click")
            {
                if (fields.size() != 2)
                    throw ClientError("npc_click requires an NPC VID");
                std::cout << client.npc_click(parse_uint32(fields[1], "NPC VID")) << std::endl;
            }
            else if (fields[0] == "move_item")
            {
                if (fields.size() != 6)
                    throw ClientError(
                        "move_item requires source window/cell, destination "
                        "window/cell and quantity"
                    );
                std::cout << client.move_item(
                    fields[1],
                    parse_uint32(fields[2], "source cell"),
                    fields[3],
                    parse_uint32(fields[4], "destination cell"),
                    parse_uint32(fields[5], "quantity")
                ) << std::endl;
            }
            else if (fields[0] == "revive")
            {
                if (fields.size() != 1)
                    throw ClientError("revive takes no arguments");
                std::cout << client.revive() << std::endl;
            }
            else if (fields[0] == "ride")
            {
                if (fields.size() != 1)
                    throw ClientError("ride takes no arguments");
                std::cout << client.ride() << std::endl;
            }
            else if (fields[0] == "stop")
            {
                if (fields.size() != 1)
                    throw ClientError("stop takes no arguments");
                std::cout << client.stop() << std::endl;
            }
            else
                throw ClientError("unknown command");
        }
        catch (const std::exception &error)
        {
            std::cout << error_json(error.what()) << std::endl;
        }
    }
    return 0;
}
