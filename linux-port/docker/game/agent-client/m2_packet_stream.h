#ifndef M2_PACKET_STREAM_H
#define M2_PACKET_STREAM_H

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace m2
{

constexpr size_t PACKET_NO_LENGTH = std::numeric_limits<size_t>::max();

using PacketSizeResolver = size_t (*)(const uint8_t *data, size_t available);

struct PacketSpec
{
    uint8_t header;
    const char *name;
    size_t fixed_size;
    size_t length_offset;
    uint8_t length_width;
    size_t min_size;
    size_t max_size;
    PacketSizeResolver size_resolver;
};

constexpr PacketSpec fixed_packet(uint8_t header, const char *name, size_t size)
{
    return PacketSpec{header, name, size, PACKET_NO_LENGTH, 0, size, size, nullptr};
}

constexpr PacketSpec length_prefixed_packet(
    uint8_t header,
    const char *name,
    size_t length_offset,
    uint8_t length_width,
    size_t min_size,
    size_t max_size
)
{
    return PacketSpec{
        header,
        name,
        0,
        length_offset,
        length_width,
        min_size,
        max_size,
        nullptr
    };
}

constexpr PacketSpec resolved_packet(
    uint8_t header,
    const char *name,
    size_t min_size,
    size_t max_size,
    PacketSizeResolver resolver
)
{
    return PacketSpec{
        header,
        name,
        0,
        PACKET_NO_LENGTH,
        0,
        min_size,
        max_size,
        resolver
    };
}

class PacketFramingError : public std::runtime_error
{
public:
    explicit PacketFramingError(const std::string &message) : std::runtime_error(message) {}
};

class PacketRegistry
{
public:
    PacketRegistry() : known_{} {}

    void add(const PacketSpec &spec)
    {
        if (!spec.name || !*spec.name)
            throw PacketFramingError("packet name is required");
        if (known_[spec.header])
            throw PacketFramingError("duplicate packet header");
        if (spec.fixed_size == 0)
        {
            if (spec.size_resolver)
            {
                if (
                    spec.length_offset != PACKET_NO_LENGTH ||
                    spec.length_width != 0 ||
                    spec.min_size == 0 ||
                    spec.max_size < spec.min_size
                )
                    throw PacketFramingError("invalid resolved packet specification");
            }
            else if (
                spec.length_offset == PACKET_NO_LENGTH ||
                (spec.length_width != 1 && spec.length_width != 2 && spec.length_width != 4) ||
                spec.min_size == 0 || spec.max_size < spec.min_size ||
                spec.length_offset > spec.min_size ||
                spec.length_offset > std::numeric_limits<size_t>::max() - spec.length_width ||
                spec.length_offset + spec.length_width > spec.min_size
            )
            {
                throw PacketFramingError("invalid length-prefixed packet specification");
            }
        }
        else if (
            spec.length_offset != PACKET_NO_LENGTH || spec.length_width != 0 ||
            spec.min_size != spec.fixed_size || spec.max_size != spec.fixed_size ||
            spec.size_resolver
        )
        {
            throw PacketFramingError("invalid fixed packet specification");
        }
        specs_[spec.header] = spec;
        known_[spec.header] = true;
    }

    const PacketSpec *find(uint8_t header) const
    {
        return known_[header] ? &specs_[header] : nullptr;
    }

private:
    std::array<PacketSpec, 256> specs_{};
    std::array<bool, 256> known_;
};

struct PacketFrame
{
    const PacketSpec *spec;
    std::vector<uint8_t> bytes;
};

class PacketFramer
{
public:
    explicit PacketFramer(
        const PacketRegistry &registry,
        size_t max_buffered = 1024 * 1024,
        const char *phase = nullptr
    )
        : registry_(registry), max_buffered_(max_buffered), phase_(phase), cursor_(0)
    {
        if (!max_buffered_)
            throw PacketFramingError("packet input buffer limit must be positive");
    }

    std::vector<PacketFrame> push(const uint8_t *data, size_t length)
    {
        const size_t available_before = buffered_size();
        if (available_before > max_buffered_)
            throw PacketFramingError("packet input buffer invariant was violated");
        if (length && !data)
            throw PacketFramingError("packet input is null");
        if (length > max_buffered_ - available_before)
            throw PacketFramingError(
                context() + "packet input buffer exceeded its limit (buffered " +
                std::to_string(available_before) + ", received " +
                std::to_string(length) + ", limit " + std::to_string(max_buffered_) + ")"
            );
        if (length)
            buffer_.insert(buffer_.end(), data, data + length);

        std::vector<PacketFrame> frames;
        while (true)
        {
            const size_t available = buffered_size();
            if (!available)
                break;

            const uint8_t header = buffer_[cursor_];
            if (header == 0)
            {
                ++cursor_;
                continue;
            }
            const PacketSpec *spec = registry_.find(header);
            if (!spec)
            {
                std::string message =
                    context() + "unknown incoming packet header " + std::to_string(header) +
                    " at buffered offset 0 (available " + std::to_string(available) +
                    ", prefix " + prefix_hex() + ")";
                if (last_header_)
                    message +=
                        " after packet header " + std::to_string(last_header_) +
                        " size " + std::to_string(last_frame_size_);
                throw PacketFramingError(message);
            }

            size_t frame_size = spec->fixed_size;
            if (spec->size_resolver)
            {
                frame_size = spec->size_resolver(
                    buffer_.data() + cursor_,
                    available
                );
                if (!frame_size)
                    break;
                if (frame_size < spec->min_size || frame_size > spec->max_size)
                {
                    throw PacketFramingError(
                        context() + "invalid " + spec->name + " packet length " +
                        std::to_string(frame_size) + " (allowed " +
                        std::to_string(spec->min_size) + ".." +
                        std::to_string(spec->max_size) + ")"
                    );
                }
            }
            else if (!frame_size)
            {
                if (available < spec->length_offset + spec->length_width)
                    break;
                uint64_t declared_size = 0;
                for (uint8_t index = 0; index < spec->length_width; ++index)
                {
                    declared_size |= static_cast<uint64_t>(
                        buffer_[cursor_ + spec->length_offset + index]
                    ) << (index * 8);
                }
                if (declared_size < spec->min_size || declared_size > spec->max_size)
                {
                    throw PacketFramingError(
                        context() + "invalid " + spec->name + " packet length " +
                        std::to_string(declared_size) + " (allowed " +
                        std::to_string(spec->min_size) + ".." +
                        std::to_string(spec->max_size) + ")"
                    );
                }
                frame_size = static_cast<size_t>(declared_size);
            }

            if (available < frame_size)
                break;

            PacketFrame frame;
            frame.spec = spec;
            frame.bytes.assign(
                buffer_.begin() + static_cast<std::ptrdiff_t>(cursor_),
                buffer_.begin() + static_cast<std::ptrdiff_t>(cursor_ + frame_size)
            );
            frames.push_back(std::move(frame));
            last_header_ = header;
            last_frame_size_ = frame_size;
            cursor_ += frame_size;
        }

        compact();
        return frames;
    }

    void finish() const
    {
        const size_t available = buffered_size();
        if (!available)
            return;

        const uint8_t header = buffer_[cursor_];
        const PacketSpec *spec = registry_.find(header);
        if (!spec)
            throw PacketFramingError(
                context() + "unexpected EOF after " + std::to_string(available) +
                " bytes: unknown incoming packet header " + std::to_string(header)
            );

        size_t expected = spec->fixed_size;
        if (spec->size_resolver)
        {
            expected = spec->size_resolver(
                buffer_.data() + cursor_,
                available
            );
            if (!expected)
            {
                throw PacketFramingError(
                    context() + "unexpected EOF in " + spec->name +
                    " packet: need at least " + std::to_string(spec->min_size) +
                    " bytes, have " + std::to_string(available)
                );
            }
            if (expected < spec->min_size || expected > spec->max_size)
            {
                throw PacketFramingError(
                    context() + "invalid " + spec->name + " packet length " +
                    std::to_string(expected) + " at EOF"
                );
            }
        }
        else if (!expected)
        {
            const size_t prefix_size = spec->length_offset + spec->length_width;
            if (available < prefix_size)
            {
                throw PacketFramingError(
                    context() + "unexpected EOF in " + spec->name +
                    " packet length prefix: need " + std::to_string(prefix_size) +
                    " bytes, have " + std::to_string(available)
                );
            }
            uint64_t declared_size = 0;
            for (uint8_t index = 0; index < spec->length_width; ++index)
            {
                declared_size |= static_cast<uint64_t>(
                    buffer_[cursor_ + spec->length_offset + index]
                ) << (index * 8);
            }
            if (declared_size < spec->min_size || declared_size > spec->max_size)
            {
                throw PacketFramingError(
                    context() + "invalid " + spec->name + " packet length " +
                    std::to_string(declared_size) + " at EOF"
                );
            }
            expected = static_cast<size_t>(declared_size);
        }
        throw PacketFramingError(
            context() + "unexpected EOF in " + spec->name + " packet: need " +
            std::to_string(expected) + " bytes, have " + std::to_string(available)
        );
    }

    size_t buffered_size() const
    {
        return buffer_.size() - cursor_;
    }

    void clear()
    {
        buffer_.clear();
        cursor_ = 0;
    }

private:
    std::string prefix_hex() const
    {
        static constexpr char digits[] = "0123456789abcdef";
        const size_t count = buffered_size() < 16 ? buffered_size() : 16;
        std::string result;
        result.reserve(count * 3);
        for (size_t index = 0; index < count; ++index)
        {
            if (index)
                result.push_back(' ');
            const uint8_t value = buffer_[cursor_ + index];
            result.push_back(digits[value >> 4]);
            result.push_back(digits[value & 0x0f]);
        }
        return result;
    }

    std::string context() const
    {
        if (!phase_ || !*phase_)
            return "packet framing error: ";
        return "packet framing error (phase " + std::string(phase_) + "): ";
    }

    void compact()
    {
        if (!cursor_)
            return;
        if (cursor_ == buffer_.size())
        {
            buffer_.clear();
            cursor_ = 0;
            return;
        }
        buffer_.erase(
            buffer_.begin(),
            buffer_.begin() + static_cast<std::ptrdiff_t>(cursor_)
        );
        cursor_ = 0;
    }

    const PacketRegistry &registry_;
    size_t max_buffered_;
    const char *phase_;
    uint8_t last_header_ = 0;
    size_t last_frame_size_ = 0;
    std::vector<uint8_t> buffer_;
    size_t cursor_;
};

}

#endif
