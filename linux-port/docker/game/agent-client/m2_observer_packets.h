#pragma once

#include <cstdint>

namespace m2 {

inline constexpr std::uint8_t HEADER_GC_OBSERVER_ADD = 96;
inline constexpr std::uint8_t HEADER_GC_OBSERVER_REMOVE = 97;
inline constexpr std::uint8_t HEADER_GC_OBSERVER_MOVE = 98;

#pragma pack(push, 1)
struct ObserverAddPacket
{
    std::uint8_t header;
    std::uint32_t vid;
    std::uint16_t x;
    std::uint16_t y;
};

struct ObserverRemovePacket
{
    std::uint8_t header;
    std::uint32_t vid;
};

struct ObserverMovePacket
{
    std::uint8_t header;
    std::uint32_t vid;
    std::uint16_t x;
    std::uint16_t y;
};
#pragma pack(pop)

static_assert(sizeof(ObserverAddPacket) == 9);
static_assert(sizeof(ObserverRemovePacket) == 5);
static_assert(sizeof(ObserverMovePacket) == 9);

} // namespace m2
