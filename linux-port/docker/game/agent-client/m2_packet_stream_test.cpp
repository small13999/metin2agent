#include "m2_packet_stream.h"

#include <cassert>
#include <cstdint>
#include <exception>
#include <iostream>
#include <random>
#include <string>
#include <vector>


namespace
{

bool throws_framing(const auto &call)
{
    try
    {
        call();
    }
    catch (const m2::PacketFramingError &)
    {
        return true;
    }
    return false;
}

size_t test_resolved_packet_size(const uint8_t *data, size_t available)
{
    if (available < 2)
        return 0;
    return 2 + data[1];
}

void test_resolved_packet()
{
    m2::PacketRegistry registry;
    registry.add(m2::resolved_packet(7, "flagged", 2, 8, test_resolved_packet_size));
    registry.add(m2::fixed_packet(44, "ping", 1));
    m2::PacketFramer framer(registry);

    const uint8_t first[] = {7, 3, 'a'};
    assert(framer.push(first, sizeof(first)).empty());
    const uint8_t rest[] = {'b', 'c', 44};
    const std::vector<m2::PacketFrame> frames = framer.push(rest, sizeof(rest));
    assert(frames.size() == 2);
    assert(frames[0].spec->name == std::string("flagged"));
    assert(frames[0].bytes == std::vector<uint8_t>({7, 3, 'a', 'b', 'c'}));
    assert(frames[1].spec->name == std::string("ping"));
    assert(framer.buffered_size() == 0);
}
bool throws_with_message(const auto &call, const std::string &fragment)
{
    try
    {
        call();
    }
    catch (const m2::PacketFramingError &error)
    {
        return std::string(error.what()).find(fragment) != std::string::npos;
    }
    return false;
}


void test_partial_fixed_packet()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 1));
    registry.add(m2::fixed_packet(253, "phase", 2));
    m2::PacketFramer framer(registry);

    const uint8_t phase[] = {253, 5};
    assert(framer.push(phase, 1).empty());
    const std::vector<m2::PacketFrame> frames = framer.push(phase + 1, 1);
    assert(frames.size() == 1);
    assert(frames[0].spec->name == std::string("phase"));
    assert(frames[0].bytes == std::vector<uint8_t>({253, 5}));
    assert(framer.buffered_size() == 0);
}

void test_concatenated_and_variable_packets()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 1));
    registry.add(m2::fixed_packet(253, "phase", 2));
    registry.add(m2::length_prefixed_packet(4, "chat", 1, 2, 4, 64));
    m2::PacketFramer framer(registry);

    const uint8_t first[] = {44, 253, 5, 4, 7, 0, 1};
    assert(framer.push(first, sizeof(first)).size() == 2);
    assert(framer.buffered_size() == 4);

    const uint8_t rest[] = {2, 3, 4};
    const std::vector<m2::PacketFrame> frames = framer.push(rest, sizeof(rest));
    assert(frames.size() == 1);
    assert(frames[0].spec->name == std::string("chat"));
    assert(frames[0].bytes == std::vector<uint8_t>({4, 7, 0, 1, 2, 3, 4}));
    assert(framer.buffered_size() == 0);
}
void test_zero_padding_is_ignored()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 1));
    registry.add(m2::fixed_packet(253, "phase", 2));
    m2::PacketFramer framer(registry);

    const uint8_t padded[] = {0, 0, 44, 0, 253, 5};
    const std::vector<m2::PacketFrame> frames = framer.push(padded, sizeof(padded));
    assert(frames.size() == 2);
    assert(frames[0].spec->name == std::string("ping"));
    assert(frames[1].spec->name == std::string("phase"));
    assert(framer.buffered_size() == 0);
    framer.finish();
}


void test_unknown_header_fails_closed()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 1));
    m2::PacketFramer framer(registry);
    const uint8_t unknown[] = {99};
    assert(throws_framing([&]() { framer.push(unknown, sizeof(unknown)); }));
}

void test_invalid_variable_length_fails_closed()
{
    m2::PacketRegistry registry;
    registry.add(m2::length_prefixed_packet(4, "chat", 1, 2, 4, 64));
    m2::PacketFramer framer(registry);
    const uint8_t too_short[] = {4, 3, 0};
    assert(throws_framing([&]() { framer.push(too_short, sizeof(too_short)); }));

    framer.clear();
    const uint8_t too_large[] = {4, 65, 0};
    assert(throws_framing([&]() { framer.push(too_large, sizeof(too_large)); }));
}

void test_registry_rejects_bad_specs()
{
    m2::PacketRegistry registry;
    assert(throws_framing([&]() {
        registry.add(m2::length_prefixed_packet(4, "bad", 1, 3, 4, 64));
    }));
    registry.add(m2::fixed_packet(44, "ping", 1));
    assert(throws_framing([&]() { registry.add(m2::fixed_packet(44, "again", 1)); }));
    assert(throws_framing([&]() { registry.add(m2::fixed_packet(45, "zero", 0)); }));
}
void test_eof_diagnostics()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 3));
    registry.add(m2::length_prefixed_packet(4, "chat", 1, 2, 4, 64));

    m2::PacketFramer fixed_framer(registry, 64, "game");
    const uint8_t fixed_partial[] = {44, 1};
    assert(fixed_framer.push(fixed_partial, sizeof(fixed_partial)).empty());
    assert(throws_with_message(
        [&]() { fixed_framer.finish(); },
        "phase game"
    ));
    assert(throws_with_message(
        [&]() { fixed_framer.finish(); },
        "need 3 bytes, have 2"
    ));

    m2::PacketFramer prefix_framer(registry, 64, "auth");
    const uint8_t prefix_partial[] = {4};
    assert(prefix_framer.push(prefix_partial, sizeof(prefix_partial)).empty());
    assert(throws_with_message(
        [&]() { prefix_framer.finish(); },
        "length prefix"
    ));

    prefix_framer.clear();
    const uint8_t body_partial[] = {4, 10, 0, 1};
    assert(prefix_framer.push(body_partial, sizeof(body_partial)).empty());
    assert(throws_with_message(
        [&]() { prefix_framer.finish(); },
        "need 10 bytes, have 4"
    ));
}

void test_buffer_limit_and_null_input()
{
    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(44, "ping", 2));
    m2::PacketFramer framer(registry, 3, "limit");
    const uint8_t bytes[] = {44, 1, 44, 1};
    assert(throws_with_message(
        [&]() { framer.push(bytes, sizeof(bytes)); },
        "buffer exceeded"
    ));
    assert(throws_with_message(
        [&]() { framer.push(nullptr, 1); },
        "input is null"
    ));
}

void test_randomized_chunk_boundaries()
{
    struct Expected
    {
        uint8_t header;
        std::vector<uint8_t> bytes;
    };

    m2::PacketRegistry registry;
    registry.add(m2::fixed_packet(1, "one", 1));
    registry.add(m2::fixed_packet(2, "two", 4));
    registry.add(m2::length_prefixed_packet(3, "blob", 1, 2, 3, 96));

    std::mt19937 generator(0x40250u);
    for (size_t iteration = 0; iteration < 600; ++iteration)
    {
        std::vector<uint8_t> wire;
        std::vector<Expected> expected;
        const size_t packet_count = 1 + (generator() % 180);
        for (size_t packet = 0; packet < packet_count; ++packet)
        {
            const uint32_t choice = generator() % 3;
            if (choice == 0)
            {
                wire.push_back(1);
                expected.push_back(Expected{1, {1}});
            }
            else if (choice == 1)
            {
                const std::vector<uint8_t> bytes = {
                    2,
                    static_cast<uint8_t>(generator()),
                    static_cast<uint8_t>(generator()),
                    static_cast<uint8_t>(generator()),
                };
                wire.insert(wire.end(), bytes.begin(), bytes.end());
                expected.push_back(Expected{2, bytes});
            }
            else
            {
                const size_t body_size = 1 + (generator() % 94);
                const size_t packet_size = body_size + 2;
                std::vector<uint8_t> bytes;
                bytes.reserve(packet_size);
                bytes.push_back(3);
                bytes.push_back(static_cast<uint8_t>(packet_size));
                bytes.push_back(static_cast<uint8_t>(packet_size >> 8));
                for (size_t index = 3; index < packet_size; ++index)
                    bytes.push_back(static_cast<uint8_t>(generator()));
                wire.insert(wire.end(), bytes.begin(), bytes.end());
                expected.push_back(Expected{3, bytes});
            }
        }

        m2::PacketFramer framer(registry, 1024, "random");
        size_t offset = 0;
        size_t expected_index = 0;
        while (offset < wire.size())
        {
            const size_t chunk_size = std::min<size_t>(
                wire.size() - offset,
                1 + (generator() % 23)
            );
            const std::vector<m2::PacketFrame> frames = framer.push(
                wire.data() + offset,
                chunk_size
            );
            offset += chunk_size;
            for (const m2::PacketFrame &frame : frames)
            {
                assert(expected_index < expected.size());
                assert(frame.spec->header == expected[expected_index].header);
                assert(frame.bytes == expected[expected_index].bytes);
                ++expected_index;
            }
        }
        framer.finish();
        assert(expected_index == expected.size());
        assert(framer.buffered_size() == 0);
    }
}


}

int main()
{
    test_partial_fixed_packet();
    test_concatenated_and_variable_packets();
    test_resolved_packet();
    test_zero_padding_is_ignored();
    test_unknown_header_fails_closed();
    test_invalid_variable_length_fails_closed();
    test_registry_rejects_bad_specs();
    test_eof_diagnostics();
    test_buffer_limit_and_null_input();
    test_randomized_chunk_boundaries();
    std::cout << "m2 packet stream tests passed\n";
    return 0;
}
