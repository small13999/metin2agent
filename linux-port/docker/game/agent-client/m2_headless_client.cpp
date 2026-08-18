// Headless Metin2 login/session helper for the structured-agent MCP.
//
// stdin is a small private line protocol; stdout is one JSON object per command.
// The public API lives in agent-mcp/server.py. This process owns the encrypted
// TCP session so credentials never enter the game-core control spool.

#include "stdafx.h"
#include "cipher.h"
#include "sequence.h"

#include <arpa/inet.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <cmath>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <limits>
#include <cstring>
#include <iostream>
#include <memory>
#include <mutex>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace
{
constexpr uint8_t HEADER_CG_ATTACK = 2;
constexpr uint8_t HEADER_CG_CHAT = 3;
constexpr uint8_t HEADER_CG_CHARACTER_SELECT = 6;
constexpr uint8_t HEADER_CG_MOVE = 7;
constexpr uint8_t HEADER_CG_ENTERGAME = 10;
constexpr uint8_t HEADER_CG_ITEM_USE = 11;
constexpr uint8_t HEADER_CG_ITEM_PICKUP = 15;
constexpr uint8_t HEADER_CG_TARGET = 61;
constexpr uint8_t HEADER_CG_LOGIN2 = 109;
constexpr uint8_t HEADER_CG_LOGIN3 = 111;
constexpr uint8_t HEADER_CG_CLIENT_VERSION2 = 0xf1;
constexpr uint8_t HEADER_CG_PONG = 0xfe;
constexpr uint8_t HEADER_CG_KEY_AGREEMENT = 0xfb;

constexpr uint8_t FUNC_WAIT = 0;
constexpr uint8_t FUNC_MOVE = 1;
constexpr uint8_t FUNC_ATTACK = 2;
constexpr uint8_t CHAT_TYPE_TALKING = 0;
constexpr uint8_t INVENTORY_WINDOW = 1;
constexpr uint16_t INVENTORY_SLOT_COUNT = 90;
constexpr double MAX_CLIENT_MOVE_DISTANCE = 2500.0;
constexpr uint8_t HEADER_GC_LOGIN_SUCCESS_NEWSLOT = 32;
constexpr uint8_t HEADER_GC_PING = 44;
constexpr uint8_t HEADER_GC_EMPIRE = 90;
constexpr uint8_t HEADER_GC_AUTH_SUCCESS = 150;
constexpr uint8_t HEADER_GC_KEY_AGREEMENT_COMPLETED = 0xfa;
constexpr uint8_t HEADER_GC_KEY_AGREEMENT = 0xfb;
constexpr uint8_t HEADER_GC_PHASE = 0xfd;
constexpr uint8_t HEADER_GC_HANDSHAKE = 0xff;
constexpr uint8_t HEADER_GC_LOGIN_FAILURE = 7;

constexpr uint8_t PHASE_LOGIN = 2;
constexpr uint8_t PHASE_SELECT = 3;
constexpr uint8_t PHASE_LOADING = 4;
constexpr uint8_t PHASE_AUTH = 10;

constexpr size_t LOGIN_LEN = 31;
constexpr size_t PASSWORD_LEN = 17;
constexpr size_t CHARACTER_LEN = 25;
constexpr size_t GUILD_LEN = 13;
constexpr size_t PLAYER_COUNT = 4;

#pragma pack(push, 1)
struct HandshakePacket
{
    uint8_t header;
    uint32_t handshake;
    uint32_t time;
    int32_t delta;
};

struct AttackPacket
{
    uint8_t header;
    uint8_t type;
    uint32_t vid;
    uint8_t process_crc_piece;
    uint8_t file_crc_piece;
};

struct MovePacket
{
    uint8_t header;
    uint8_t function;
    uint8_t argument;
    uint8_t rotation;
    int32_t x;
    int32_t y;
    uint32_t time;
};

struct TargetPacket
{
    uint8_t header;
    uint32_t vid;
};

struct ItemPickupPacket
{
    uint8_t header;
    uint32_t vid;
};

struct ItemPosition
{
    uint8_t window;
    uint16_t cell;
};

struct ItemUsePacket
{
    uint8_t header;
    ItemPosition position;
};

struct ChatPacket
{
    uint8_t header;
    uint16_t size;
    uint8_t type;
};
struct KeyAgreementPacket
{
    uint8_t header;
    uint16_t agreed_length;
    uint16_t data_length;
    uint8_t data[256];
};

struct Login3Packet
{
    uint8_t header;
    char login[LOGIN_LEN];
    char password[PASSWORD_LEN];
    uint32_t client_key[4];
};

struct Login2Packet
{
    uint8_t header;
    char login[LOGIN_LEN];
    uint32_t login_key;
    uint32_t client_key[4];
};

struct ClientVersionPacket
{
    uint8_t header;
    char filename[33];
    char timestamp[33];
};

struct SimplePlayerPacket
{
    uint32_t id;
    char name[CHARACTER_LEN];
    uint8_t job;
    uint8_t level;
    uint32_t play_minutes;
    uint8_t st;
    uint8_t ht;
    uint8_t dx;
    uint8_t iq;
    uint16_t main_part;
    uint8_t change_name;
    uint16_t hair_part;
    uint8_t dummy[4];
    int32_t x;
    int32_t y;
    int32_t address;
    uint16_t port;
    uint8_t skill_group;
};

struct LoginSuccessPacket
{
    uint8_t header;
    SimplePlayerPacket players[PLAYER_COUNT];
    uint32_t guild_id[PLAYER_COUNT];
    char guild_name[PLAYER_COUNT][GUILD_LEN];
    uint32_t handle;
    uint32_t random_key;
};
#pragma pack(pop)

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
static_assert(sizeof(ItemUsePacket) == 4, "item use wire size");
static_assert(sizeof(ChatPacket) == 4, "chat wire size");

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

std::string action_json(const char *name)
{
    return std::string("{\"ok\":true,\"action\":{\"name\":") + json_string(name) +
        ",\"sent\":true,\"transport\":\"client-protocol-unverified\"}}";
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
                handshake.header = header;
                receive_all(reinterpret_cast<uint8_t *>(&handshake) + 1, sizeof(handshake) - 1);
                local_time_base_ = monotonic_time();
                server_time_base_ = handshake.time + static_cast<uint32_t>(handshake.delta);
                server_time_ready_ = true;
                handshake.time += static_cast<uint32_t>(handshake.delta) * 2u;
                handshake.delta = 0;
                send_all(&handshake, sizeof(handshake));
                continue;
            }
            if (header == HEADER_GC_KEY_AGREEMENT)
            {
                server_key.header = header;
                receive_all(reinterpret_cast<uint8_t *>(&server_key) + 1, sizeof(server_key) - 1);
                have_key = true;
                break;
            }
            throw ClientError("unexpected packet during Metin2 handshake");
        }
        if (!have_key || server_key.data_length > sizeof(server_key.data))
            throw ClientError("Metin2 key agreement did not start");

        KeyAgreementPacket client_key{};
        client_key.header = HEADER_CG_KEY_AGREEMENT;
        size_t data_length = sizeof(client_key.data);
        const size_t agreed_length = cipher_.Prepare(client_key.data, &data_length);
        if (!agreed_length || agreed_length > UINT16_MAX || data_length > UINT16_MAX)
            throw ClientError("could not prepare Metin2 key agreement");
        client_key.agreed_length = static_cast<uint16_t>(agreed_length);
        client_key.data_length = static_cast<uint16_t>(data_length);
        send_all(&client_key, sizeof(client_key));

        uint8_t completion[4]{};
        receive_all(completion, sizeof(completion));
        if (completion[0] != HEADER_GC_KEY_AGREEMENT_COMPLETED)
            throw ClientError("Metin2 key agreement completion was missing");
        if (!cipher_.Activate(true, server_key.agreed_length, server_key.data, server_key.data_length))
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

class HeadlessClient
{
public:
    HeadlessClient()
        : auth_port_(0), game_port_(0), connected_game_port_(0), login_key_(0),
          in_world_(false), player_x_(0), player_y_(0), target_vid_(0), draining_(false) {}
    ~HeadlessClient() { reset(); }

    void create(const std::string &host, int auth_port, int game_port, const std::string &login, const std::string &password)
    {
        reset();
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
        std::memcpy(request.password, password.data(), password.size());
        std::memcpy(request.client_key, client_key_, sizeof(client_key_));
        auth.send_encrypted(&request, sizeof(request));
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

    Character select(size_t index)
    {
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

        const uint8_t request[2] = {HEADER_CG_CHARACTER_SELECT, static_cast<uint8_t>(index)};
        game_->send_encrypted(request, sizeof(request));
        wait_for_phase(PHASE_LOADING);
        ClientVersionPacket version{};
        version.header = HEADER_CG_CLIENT_VERSION2;
        std::strcpy(version.filename, "m2-headless-client");
        std::strcpy(version.timestamp, "1215955205");
        game_->send_encrypted(&version, sizeof(version));
        const uint8_t enter = HEADER_CG_ENTERGAME;
        game_->send_encrypted(&enter, sizeof(enter));
        player_x_ = selected.x;
        player_y_ = selected.y;
        target_vid_ = 0;
        in_world_ = true;
        start_drain();
        return selected;
    }

    void reset()
    {
        draining_ = false;
        if (game_)
            game_->close();
        if (drain_thread_.joinable())
            drain_thread_.join();
        game_.reset();
        characters_.clear();
        login_.clear();
        login_key_ = 0;
        connected_game_port_ = 0;
        in_world_ = false;
        player_x_ = 0;
        player_y_ = 0;
        target_vid_ = 0;
    }

    std::string move_to(int32_t x, int32_t y)
    {
        require_world();
        const double dx = static_cast<double>(x) - player_x_;
        const double dy = static_cast<double>(y) - player_y_;
        if (std::hypot(dx, dy) > MAX_CLIENT_MOVE_DISTANCE)
            throw ClientError("move exceeds the normal client packet distance limit");
        send_move(FUNC_MOVE, 0, x, y, rotation_to(x, y));
        player_x_ = x;
        player_y_ = y;
        return action_json("move_to");
    }

    std::string attack(uint32_t vid, int32_t target_x, int32_t target_y)
    {
        require_world();
        if (!vid)
            throw ClientError("target VID must be positive");
        if (target_vid_ != vid)
        {
            const TargetPacket target = {HEADER_CG_TARGET, vid};
            game_->send_encrypted(&target, sizeof(target));
            target_vid_ = vid;
        }
        const uint8_t rotation = rotation_to(target_x, target_y);
        send_move(FUNC_ATTACK, 0, player_x_, player_y_, rotation);
        const AttackPacket attack = {HEADER_CG_ATTACK, 0, vid, 0, 0};
        game_->send_encrypted(&attack, sizeof(attack));
        return action_json("attack");
    }

    std::string pickup(uint32_t vid)
    {
        require_world();
        if (!vid)
            throw ClientError("item VID must be positive");
        const ItemPickupPacket packet = {HEADER_CG_ITEM_PICKUP, vid};
        game_->send_encrypted(&packet, sizeof(packet));
        return action_json("pickup");
    }

    std::string use_item(uint32_t slot)
    {
        require_world();
        if (slot >= INVENTORY_SLOT_COUNT)
            throw ClientError("inventory slot is unavailable");
        ItemUsePacket packet{};
        packet.header = HEADER_CG_ITEM_USE;
        packet.position.window = INVENTORY_WINDOW;
        packet.position.cell = static_cast<uint16_t>(slot);
        game_->send_encrypted(&packet, sizeof(packet));
        return action_json("use_item");
    }

    std::string revive()
    {
        require_world();
        send_chat("/restart_here");
        return action_json("revive");
    }

    std::string stop()
    {
        require_world();
        send_move(FUNC_WAIT, 0, player_x_, player_y_, 0);
        return action_json("stop");
    }

    std::string sync_state(int32_t x, int32_t y)
    {
        require_world();
        player_x_ = x;
        player_y_ = y;
        return "{\"ok\":true,\"synced\":true}";
    }

private:
    void require_world() const
    {
        if (!game_ || !in_world_)
            throw ClientError("select a character before sending gameplay actions");
    }

    uint32_t client_time() const
    {
        if (!game_)
            throw ClientError("Metin2 game session is unavailable");
        return game_->server_time();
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
    }
    uint32_t read_auth_result(Wire &wire)
    {
        std::vector<uint8_t> pending;
        pending.reserve(4096);
        while (pending.size() < 1024 * 1024)
        {
            const std::vector<uint8_t> chunk = wire.receive_encrypted(1);
            pending.push_back(chunk[0]);
            if (pending.size() >= 10 && pending[pending.size() - 10] == HEADER_GC_LOGIN_FAILURE)
            {
                const std::string status(reinterpret_cast<const char *>(&pending[pending.size() - 9]), 9);
                throw ClientError("authentication failed: " + fixed_string(status.data(), status.size()));
            }
            if (pending.size() >= 6 && pending[pending.size() - 6] == HEADER_GC_AUTH_SUCCESS && pending.back() == 1)
            {
                uint32_t key = 0;
                std::memcpy(&key, &pending[pending.size() - 5], sizeof(key));
                if (key)
                    return key;
            }
            if (chunk[0] == HEADER_GC_PING)
            {
                const uint8_t pong = HEADER_CG_PONG;
                wire.send_encrypted(&pong, 1);
            }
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
        request.login_key = login_key_;
        std::memcpy(request.client_key, client_key_, sizeof(client_key_));
        game_->send_encrypted(&request, sizeof(request));
        read_character_list();
    }

    uint8_t read_header_skipping_ping()
    {
        while (true)
        {
            const uint8_t header = game_->receive_encrypted(1)[0];
            if (header != HEADER_GC_PING)
                return header;
            const uint8_t pong = HEADER_CG_PONG;
            game_->send_encrypted(&pong, 1);
        }
    }

    void read_character_list()
    {
        const uint8_t first = read_header_skipping_ping();
        if (first == HEADER_GC_LOGIN_FAILURE)
        {
            const std::vector<uint8_t> status = game_->receive_encrypted(9);
            throw ClientError("game login failed: " + fixed_string(reinterpret_cast<const char *>(status.data()), status.size()));
        }
        if (first != HEADER_GC_EMPIRE)
            throw ClientError("game login did not return an empire");
        game_->receive_encrypted(1);

        const std::vector<uint8_t> phase = game_->receive_encrypted(2);
        if (phase[0] != HEADER_GC_PHASE || phase[1] != PHASE_SELECT)
            throw ClientError("game server did not enter character selection");

        LoginSuccessPacket response{};
        response.header = read_header_skipping_ping();
        if (response.header != HEADER_GC_LOGIN_SUCCESS_NEWSLOT)
            throw ClientError("game server did not return a character list");
        const std::vector<uint8_t> remainder = game_->receive_encrypted(sizeof(response) - 1);
        std::memcpy(reinterpret_cast<uint8_t *>(&response) + 1, remainder.data(), remainder.size());

        characters_.clear();
        for (size_t index = 0; index < PLAYER_COUNT; ++index)
        {
            const SimplePlayerPacket &player = response.players[index];
            characters_.push_back(Character{
                index,
                player.id,
                fixed_string(player.name, sizeof(player.name)),
                player.job,
                player.level,
                player.play_minutes,
                player.x,
                player.y,
                player.port,
                player.skill_group,
            });
        }
    }

    void wait_for_phase(uint8_t expected)
    {
        uint8_t previous = 0;
        for (size_t count = 0; count < 1024 * 1024; ++count)
        {
            const uint8_t value = game_->receive_encrypted(1)[0];
            if (previous == HEADER_GC_PHASE && value == expected)
                return;
            if (value == HEADER_GC_PING)
            {
                const uint8_t pong = HEADER_CG_PONG;
                game_->send_encrypted(&pong, 1);
            }
            previous = value;
        }
        throw ClientError("phase transition response exceeded its limit");
    }

    void start_drain()
    {
        if (draining_)
            return;
        draining_ = true;
        drain_thread_ = std::thread([this]() {
            uint8_t buffer[8192];
            auto last_pong = std::chrono::steady_clock::time_point::min();
            while (draining_ && game_)
            {
                const ssize_t received = game_->receive_encrypted_some(buffer, sizeof(buffer));
                if (received <= 0)
                    break;
                bool ping = false;
                for (ssize_t i = 0; i < received; ++i)
                    ping = ping || buffer[i] == HEADER_GC_PING;
                const auto now = std::chrono::steady_clock::now();
                if (ping && now - last_pong > std::chrono::seconds(2))
                {
                    try
                    {
                        const uint8_t pong = HEADER_CG_PONG;
                        game_->send_encrypted(&pong, 1);
                        last_pong = now;
                    }
                    catch (...)
                    {
                        break;
                    }
                }
            }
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
    int32_t player_x_;
    int32_t player_y_;
    uint32_t target_vid_;
    std::unique_ptr<Wire> game_;
    std::vector<Character> characters_;
    std::atomic<bool> draining_;
    std::thread drain_thread_;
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
            else if (fields[0] == "sync")
            {
                if (fields.size() != 3)
                    throw ClientError("sync requires x and y");
                std::cout << client.sync_state(
                    parse_int32(fields[1], "x"),
                    parse_int32(fields[2], "y")
                ) << std::endl;
            }
            else if (fields[0] == "move")
            {
                if (fields.size() != 3)
                    throw ClientError("move requires x and y");
                std::cout << client.move_to(
                    parse_int32(fields[1], "x"),
                    parse_int32(fields[2], "y")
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
            else if (fields[0] == "revive")
            {
                if (fields.size() != 1)
                    throw ClientError("revive takes no arguments");
                std::cout << client.revive() << std::endl;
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
