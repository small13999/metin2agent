#include "m2_attack_crc.h"

#include <cassert>
#include <cstdint>

int main()
{
    m2::AttackCrc crc(0x11223344u, 0xaabbccddu);
    assert(crc.configured());
    assert(crc.next_piece_index() == 0);
    const uint8_t expected[] = {0x22, 0xc3, 0x8f, 0xe0, 0x05, 0x72, 0x3a, 0xaf};
    for (const uint8_t piece : expected)
        assert(crc.next_piece() == piece);
    assert(crc.next_piece_index() == 0);

    crc.reset();
    const m2::AttackCrcPair first = crc.next_pair();
    assert(first.process_piece == expected[0]);
    assert(first.file_piece == expected[1]);
    assert(crc.next_piece_index() == 2);

    const m2::AttackCrcPair second = crc.next_pair();
    assert(second.process_piece == expected[2]);
    assert(second.file_piece == expected[3]);
    const m2::AttackCrcPair third = crc.next_pair();
    const m2::AttackCrcPair fourth = crc.next_pair();
    assert(third.process_piece == expected[4]);
    assert(third.file_piece == expected[5]);
    assert(fourth.process_piece == expected[6]);
    assert(fourth.file_piece == expected[7]);
    assert(crc.next_piece_index() == 0);

    crc.clear();
    assert(!crc.configured());
    assert(crc.next_piece_index() == 0);
    assert(crc.next_pair().process_piece == 0);
    assert(crc.next_piece_index() == 0);

    crc.configure(0, 0);
    assert(crc.next_pair().process_piece == m2::AttackCrc::XOR_TABLE[0]);
    assert(crc.next_piece_index() == 2);
    return 0;
}
