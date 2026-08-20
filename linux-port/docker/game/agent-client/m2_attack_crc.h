#ifndef M2_ATTACK_CRC_H
#define M2_ATTACK_CRC_H

#include <array>
#include <cstddef>
#include <cstdint>

namespace m2
{
struct AttackCrcPair
{
    uint8_t process_piece;
    uint8_t file_piece;
};

// Models the exact two-piece state consumed by TPacketCGAttack. The values are
// supplied by the client build/runtime because the Windows reference client
// derives them from its executable image and file bytes.
class AttackCrc
{
public:
    static constexpr std::array<uint8_t, 8> XOR_TABLE = {
        102, 30, 188, 44, 39, 201, 43, 5,
    };

    AttackCrc() = default;
    AttackCrc(uint32_t process_crc, uint32_t file_crc)
    {
        configure(process_crc, file_crc);
    }

    void configure(uint32_t process_crc, uint32_t file_crc)
    {
        process_crc_ = process_crc;
        file_crc_ = file_crc;
        configured_ = true;
        reset();
    }

    void clear()
    {
        process_crc_ = 0;
        file_crc_ = 0;
        configured_ = false;
        reset();
    }

    void reset()
    {
        piece_index_ = 0;
    }

    bool configured() const
    {
        return configured_;
    }

    size_t next_piece_index() const
    {
        return piece_index_;
    }

    uint8_t next_piece()
    {
        if (!configured_)
            return 0;

        const size_t byte_index = piece_index_ / 2;
        const uint32_t source = (piece_index_ & 1) ? file_crc_ : process_crc_;
        const uint8_t piece = static_cast<uint8_t>(source >> (byte_index * 8));
        const uint8_t output = static_cast<uint8_t>(piece ^ XOR_TABLE[piece_index_]);
        piece_index_ = (piece_index_ + 1) % XOR_TABLE.size();
        return output;
    }

    AttackCrcPair next_pair()
    {
        return {next_piece(), next_piece()};
    }

private:
    uint32_t process_crc_ = 0;
    uint32_t file_crc_ = 0;
    size_t piece_index_ = 0;
    bool configured_ = false;
};
}

#endif
