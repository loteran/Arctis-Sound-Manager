package oled

import (
	"fmt"
	"time"
)

// Protocol builds the HID reports for one OLED controller family
// (oled_protocol.py). Packets are the bytes handed to the transport: the
// report id first, except on unnumbered (report id 0x00) devices.
type Protocol interface {
	DisplayWidth() int
	DisplayHeight() int
	CanGoDark() bool
	BuildFramePackets(pixels []byte, width, height int) [][]byte
	BuildBrightnessPacket(level int) []byte
	BuildReturnToUIPacket() []byte
	// BuildPreamblePackets are the control reports a frame needs first,
	// PreambleTiming how long they hold and the pause after each.
	BuildPreamblePackets() [][]byte
	PreambleTiming() (refresh, gap time.Duration)
	BuildBlankFramePackets() [][]byte
}

// Nova constants (OledProtocol class attributes).
const (
	CmdScreen        = 0x93
	CmdBrightness    = 0x85
	CmdReturnUI      = 0x95
	MaxStripWidth    = 64
	MaxBrightness    = 10
	DefaultReportID  = 0x06
	DefaultWidth     = 128
	DefaultHeight    = 64
	DefaultFrameSize = 1024
	DefaultControlSz = 64
)

// NovaProtocol is oled_protocol.OledProtocol: 0x93 strips of at most 64
// columns, or one rotated frame when Transpose.
type NovaProtocol struct {
	ReportID          int
	Width, Height     int
	FrameReportSize   int
	ControlReportSize int
	MinBrightness     int
	Transpose         bool
	YOffset           int
}

// NewNovaProtocol is OledProtocol() with its defaults (Nova Pro Wireless).
func NewNovaProtocol() *NovaProtocol {
	return &NovaProtocol{ReportID: DefaultReportID, Width: DefaultWidth, Height: DefaultHeight,
		FrameReportSize: DefaultFrameSize, ControlReportSize: DefaultControlSz}
}

func (p *NovaProtocol) DisplayWidth() int  { return p.Width }
func (p *NovaProtocol) DisplayHeight() int { return p.Height }
func (p *NovaProtocol) CanGoDark() bool    { return p.MinBrightness == 0 }

func (p *NovaProtocol) BuildFramePackets(pixels []byte, width, height int) [][]byte {
	if p.Transpose {
		header := []int{p.ReportID, CmdScreen, 0, 0, height, width}
		return [][]byte{buildPacket(p.ReportID, header, rowMajorToRotatedLSB(pixels, width, height), p.FrameReportSize)}
	}
	padded := padHeight(height)
	var out [][]byte
	for srcX := 0; srcX < width; {
		strip := min(MaxStripWidth, width-srcX)
		body := rowMajorToColumnMajorLSB(pixels, width, height, padded, srcX, strip)
		header := []int{p.ReportID, CmdScreen, srcX, p.YOffset, strip, padded}
		out = append(out, buildPacket(p.ReportID, header, body, p.FrameReportSize))
		srcX += strip
	}
	return out
}

func (p *NovaProtocol) BuildBrightnessPacket(level int) []byte {
	c := max(p.MinBrightness, min(MaxBrightness, level))
	return buildPacket(p.ReportID, []int{p.ReportID, CmdBrightness, c, 0, 0, 0}, nil, p.ControlReportSize)
}

func (p *NovaProtocol) BuildReturnToUIPacket() []byte {
	return buildPacket(p.ReportID, []int{p.ReportID, CmdReturnUI, 0, 0, 0, 0}, nil, p.ControlReportSize)
}

func (p *NovaProtocol) BuildPreamblePackets() [][]byte               { return nil }
func (p *NovaProtocol) PreambleTiming() (refresh, gap time.Duration) { return 0, 0 }

func (p *NovaProtocol) BuildBlankFramePackets() [][]byte {
	return p.BuildFramePackets(make([]byte, (p.Width+7)/8*p.Height), p.Width, p.Height)
}

func padHeight(h int) int { return (h + 7) / 8 * 8 }

func pixelOn(pixels []byte, idx, bit int) bool {
	return idx < len(pixels) && (pixels[idx]>>bit)&1 != 0
}

// rowMajorToRotatedLSB is _row_major_msb_to_rotated_lsb.
func rowMajorToRotatedLSB(pixels []byte, width, height int) []int {
	stride := (width + 7) / 8
	padded := padHeight(height)
	body := make([]int, width*padded/8)
	for y := 0; y < height; y++ {
		for x := 0; x < width; x++ {
			if pixelOn(pixels, y*stride+x/8, 7-x%8) {
				bit := x*padded + (height - 1 - y)
				body[bit/8] |= 1 << (bit % 8)
			}
		}
	}
	return body
}

// rowMajorToColumnMajorLSB is _row_major_msb_to_column_major_lsb.
func rowMajorToColumnMajorLSB(pixels []byte, width, height, padded, srcX, strip int) []int {
	pages := padded / 8
	body := make([]int, strip*pages)
	for row := 0; row < height; row++ {
		for lc := 0; lc < strip; lc++ {
			gc := srcX + lc
			if pixelOn(pixels, row*((width+7)/8)+gc/8, 7-gc%8) {
				body[lc*pages+row/8] |= 1 << (row % 8)
			}
		}
	}
	return body
}

// buildPacket is _build_packet: header + body, zero padded or cut to size;
// report id 0x00 drops the leading byte.
func buildPacket(reportID int, header, body []int, size int) []byte {
	payload := make([]byte, 0, max(size, len(header)+len(body)))
	for _, v := range header {
		payload = append(payload, byte(v))
	}
	for _, v := range body {
		payload = append(payload, byte(v))
	}
	for len(payload) < size {
		payload = append(payload, 0)
	}
	if size >= 0 && len(payload) > size {
		payload = payload[:size]
	}
	if reportID == 0 {
		if len(payload) == 0 {
			return payload
		}
		return payload[1:]
	}
	return payload
}

// Siberia 840 constants.
const (
	CmdWriteMode    = 0xD0
	CmdWriteOffset  = 0xD1
	CmdDisplay      = 0xD2
	CheckByte       = 0xAA
	PreambleRefresh = 10 * time.Second
	PreambleGap     = 250 * time.Millisecond
)

// Packings are SiberiaOledProtocol.PACKINGS.
var Packings = []string{"column_msb", "column_lsb", "row_msb", "row_lsb", "page_lsb"}

// SiberiaProtocol is oled_protocol.SiberiaOledProtocol (Arctis Pro
// Wireless): whole frames via 0xD2 after a write-mode/offset preamble.
type SiberiaProtocol struct {
	NovaProtocol
	Packing string
}

// NewSiberiaProtocol checks the packing like the Python constructor.
func NewSiberiaProtocol(base NovaProtocol, packing string) (*SiberiaProtocol, error) {
	if !contains(Packings, packing) {
		return nil, fmt.Errorf("Unknown OLED packing '%s'", packing)
	}
	return &SiberiaProtocol{NovaProtocol: base, Packing: packing}, nil
}

func (p *SiberiaProtocol) BuildFramePackets(pixels []byte, width, height int) [][]byte {
	body := Pack(pixels, width, height, p.Packing)
	return [][]byte{buildPacket(p.ReportID, []int{p.ReportID, CmdDisplay, 0}, body, p.FrameReportSize)}
}

func (p *SiberiaProtocol) BuildPreamblePackets() [][]byte {
	return [][]byte{
		buildPacket(p.ReportID, []int{p.ReportID, CmdWriteMode, 0x01, 0x0F}, nil, p.ControlReportSize),
		buildPacket(p.ReportID, []int{p.ReportID, CmdWriteOffset, 0x00, 0x10}, nil, p.ControlReportSize),
	}
}

func (p *SiberiaProtocol) PreambleTiming() (refresh, gap time.Duration) {
	return PreambleRefresh, PreambleGap
}

func (p *SiberiaProtocol) BuildBrightnessPacket(level int) []byte {
	c := max(p.MinBrightness, min(MaxBrightness, level))
	return buildPacket(p.ReportID, []int{p.ReportID, CmdBrightness, CheckByte, c}, nil, p.ControlReportSize)
}

func (p *SiberiaProtocol) BuildReturnToUIPacket() []byte {
	return buildPacket(p.ReportID, []int{p.ReportID, CmdWriteMode, 0, 0}, nil, p.ControlReportSize)
}

func (p *SiberiaProtocol) BuildBlankFramePackets() [][]byte {
	return p.BuildFramePackets(make([]byte, (p.Width+7)/8*p.Height), p.Width, p.Height)
}

// Pack is SiberiaOledProtocol.pack: a row-major MSB-first image in packing.
func Pack(pixels []byte, width, height int, packing string) []int {
	stride := (width + 7) / 8
	column := len(packing) >= 6 && packing[:6] == "column"
	page := len(packing) >= 4 && packing[:4] == "page"
	lsb := len(packing) >= 3 && packing[len(packing)-3:] == "lsb"
	pages := (height + 7) / 8
	n := stride * height
	if column || page {
		n = width * pages
	}
	out := make([]int, n)
	for y := 0; y < height; y++ {
		for x := 0; x < width; x++ {
			if !pixelOn(pixels, y*stride+x/8, 7-x%8) {
				continue
			}
			var index, pos int
			switch {
			case page:
				index, pos = (y/8)*width+x, y%8
			case column:
				index, pos = x*pages+y/8, y%8
			default:
				index, pos = y*stride+x/8, x%8
			}
			if lsb {
				out[index] |= 1 << pos
			} else {
				out[index] |= 1 << (7 - pos)
			}
		}
	}
	return out
}
