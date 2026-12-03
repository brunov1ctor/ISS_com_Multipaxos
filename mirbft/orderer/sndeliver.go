// Entrega do multicast em ordem global: cada nó entrega os logs dos seus grupos juntos, em ordem
// de SN, como o ISS entrega o log único. Os grupos decidem em paralelo; só a entrega espera.
// Cross-op: cada grupo decide a sua cópia num SN próprio e avisa os outros grupos tocados
// (SN_POS); a posição final é a maior entre as cópias.
package orderer

import (
	"container/heap"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/hyperledger-labs/mirbft/config"
	pb "github.com/hyperledger-labs/mirbft/protobufs"
)

const SYSTEM_SN_POS = "SYSTEM:SN_POS:"

// snPos é a posição de um item: SN do lote e índice dentro dele.
type snPos struct {
	sn  int32
	idx int32
}

func (a snPos) less(b snPos) bool { return a.sn < b.sn || (a.sn == b.sn && a.idx < b.idx) }

// deliveredReq é uma requisição entregue, com o SN do lote de origem.
type deliveredReq struct {
	sn     int32
	leader bool // este nó foi o líder do SN (só ele notifica o proxy no benchmark)
	req    *pb.ClientRequest
}

type snItem struct {
	pos    snPos
	gid    uint32
	leader bool
	req    *pb.ClientRequest
	cross  *snCross // nil em single-group
}

// snCross acompanha uma cross-op até todas as posições serem conhecidas.
type snCross struct {
	id     string
	groups []uint32
	known  map[uint32]snPos  // posição da cópia em cada grupo tocado
	copies map[uint32]snItem // cópias decididas nos grupos deste nó
	since  time.Time
	resent bool
}

type snHeap []snItem

func (h snHeap) Len() int            { return len(h) }
func (h snHeap) Less(i, j int) bool  { return h[i].pos.less(h[j].pos) }
func (h snHeap) Swap(i, j int)       { h[i], h[j] = h[j], h[i] }
func (h *snHeap) Push(x interface{}) { *h = append(*h, x.(snItem)) }
func (h *snHeap) Pop() interface{} {
	old := *h
	it := old[len(old)-1]
	*h = old[:len(old)-1]
	return it
}

// snPosMsg é um aviso de posição a enviar (fora da trava).
type snPosMsg struct {
	id     string
	groups []uint32
	gid    uint32
	pos    snPos
}

// SNDeliverer junta os logs dos grupos deste nó numa única sequência por SN.
type SNDeliverer struct {
	mu     sync.Mutex
	stride int32
	next   map[uint32]int32 // menor SN ainda não decidido de cada grupo deste nó
	ready  snHeap           // itens com posição final
	open   map[string]*snCross
	done   map[string]bool // cross-ops já entregues

	sendPos func(snPosMsg)
	resend  func(req *pb.ClientRequest, gid uint32)
	out     chan []snItem
}

// NewSNDeliverer: firstSN dá o primeiro SN de cada grupo deste nó; stride = nº de grupos de dados.
func NewSNDeliverer(firstSN map[uint32]int32, stride int32, sendPos func(snPosMsg),
	resend func(*pb.ClientRequest, uint32), onDeliver func([]snItem)) *SNDeliverer {
	if stride < 1 {
		stride = 1
	}
	d := &SNDeliverer{
		stride: stride, next: map[uint32]int32{},
		open: map[string]*snCross{}, done: map[string]bool{},
		sendPos: sendPos, resend: resend, out: make(chan []snItem, 65536),
	}
	for g, sn := range firstSN {
		d.next[g] = sn
	}
	go func() {
		for items := range d.out {
			for more := true; more && len(items) < 8192; {
				select {
				case n := <-d.out:
					items = append(items, n...)
				default:
					more = false
				}
			}
			onDeliver(items)
		}
	}()
	go d.resendLoop()
	return d
}

func isMultiGroup(req *pb.ClientRequest) bool { return req != nil && len(req.TouchedGroups) > 1 }

func reqID(req *pb.ClientRequest) string {
	return fmt.Sprintf("%d:%d", req.RequestId.GetClientId(), req.RequestId.GetClientSn())
}

// OnDecided recebe o lote decidido no SN sn do grupo gid (lotes vazios também), em ordem de SN.
func (d *SNDeliverer) OnDecided(gid uint32, sn int32, batch *pb.Batch, leader bool) {
	var pos []snPosMsg
	d.mu.Lock()
	nx, ok := d.next[gid]
	if !ok || sn < nx {
		d.mu.Unlock()
		return
	}
	if batch != nil {
		for i, req := range batch.Requests {
			if req == nil || req.RequestId == nil {
				continue
			}
			it := snItem{pos: snPos{sn, int32(i)}, gid: gid, leader: leader, req: req}
			if !isMultiGroup(req) {
				heap.Push(&d.ready, it)
				continue
			}
			id := reqID(req)
			if d.done[id] {
				continue
			}
			c := d.crossLocked(id, req.TouchedGroups)
			if _, dup := c.copies[gid]; dup {
				continue // cópia repetida no mesmo grupo: vale a primeira
			}
			if _, ok := c.known[gid]; !ok {
				c.known[gid] = it.pos
			}
			it.cross = c
			c.copies[gid] = it
			pos = append(pos, snPosMsg{id: id, groups: c.groups, gid: gid, pos: it.pos})
			d.closeLocked(c)
		}
	}
	d.next[gid] = sn + d.stride
	d.drainLocked()
	d.mu.Unlock()
	for _, p := range pos {
		d.sendPos(p)
	}
}

// OnPos registra a posição da cópia de uma cross-op no grupo gid (aviso de outro nó).
func (d *SNDeliverer) OnPos(id string, groups []uint32, gid uint32, p snPos) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.done[id] || !d.touchesMine(groups) {
		return
	}
	c := d.crossLocked(id, groups)
	if _, ok := c.known[gid]; !ok {
		c.known[gid] = p
	}
	d.closeLocked(c)
	d.drainLocked()
}

func (d *SNDeliverer) touchesMine(groups []uint32) bool {
	for _, g := range groups {
		if _, ok := d.next[g]; ok {
			return true
		}
	}
	return false
}

func (d *SNDeliverer) crossLocked(id string, groups []uint32) *snCross {
	c := d.open[id]
	if c == nil {
		c = &snCross{id: id, groups: append([]uint32(nil), groups...),
			known: map[uint32]snPos{}, copies: map[uint32]snItem{}, since: time.Now()}
		d.open[id] = c
	}
	return c
}

// closeLocked: com todas as posições e as cópias dos grupos deste nó, a cross-op fica pronta
// na maior posição.
func (d *SNDeliverer) closeLocked(c *snCross) {
	if len(c.known) < len(c.groups) {
		return
	}
	var final snPos
	var at snItem
	for _, g := range c.groups {
		if _, mine := d.next[g]; mine {
			it, ok := c.copies[g]
			if !ok {
				return
			}
			at = it
		}
		if p := c.known[g]; final.less(p) {
			final = p
		}
	}
	delete(d.open, c.id)
	at.pos = final
	heap.Push(&d.ready, at)
}

// lowerLocked: menor posição final possível de uma cross-op ainda aberta.
func (d *SNDeliverer) lowerLocked(c *snCross) snPos {
	var lb snPos
	for _, g := range c.groups {
		p, ok := c.known[g]
		if !ok {
			nx, mine := d.next[g]
			if !mine {
				continue
			}
			p = snPos{nx, 0}
		}
		if lb.less(p) {
			lb = p
		}
	}
	return lb
}

func (d *SNDeliverer) frontierLocked() int32 {
	first := true
	var f int32
	for _, nx := range d.next {
		if first || nx < f {
			f, first = nx, false
		}
	}
	return f
}

func (d *SNDeliverer) drainLocked() {
	f := d.frontierLocked()
	limit := snPos{f, 0}
	for _, c := range d.open {
		if lb := d.lowerLocked(c); lb.less(limit) {
			limit = lb
		}
	}
	var out []snItem
	for d.ready.Len() > 0 && d.ready[0].pos.less(limit) {
		it := heap.Pop(&d.ready).(snItem)
		if it.cross == nil {
			out = append(out, it)
			continue
		}
		d.done[it.cross.id] = true
		for _, g := range it.cross.groups {
			if cp, ok := it.cross.copies[g]; ok {
				cp.pos = it.pos
				out = append(out, cp)
			}
		}
	}
	if len(out) > 0 {
		d.out <- out
	}
}

// Behind: o grupo gid ficou para trás de outro grupo deste nó e atrasa a entrega.
func (d *SNDeliverer) Behind(gid uint32) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	nx, ok := d.next[gid]
	if !ok {
		return false
	}
	window := int32(config.Config.MaxInFlightSNs)
	if window < 1 {
		window = 1
	}
	for _, other := range d.next {
		if other-nx > d.stride*window {
			return true
		}
	}
	return false
}

// resendLoop: cross-op decidida aqui e sem posição de outro grupo depois de um prazo é
// reenviada a esse grupo (a cópia pode ter se perdido com o proxy).
func (d *SNDeliverer) resendLoop() {
	after := 10 * config.Config.BatchTimeout
	if after < time.Second {
		after = time.Second
	}
	for range time.Tick(after / 2) {
		type rs struct {
			req *pb.ClientRequest
			gid uint32
		}
		var todo []rs
		d.mu.Lock()
		for _, c := range d.open {
			if c.resent || len(c.copies) == 0 || time.Since(c.since) < after {
				continue
			}
			var src *snItem
			for _, it := range c.copies {
				it := it
				if src == nil || it.leader {
					src = &it
				}
			}
			if !src.leader && time.Since(c.since) < 2*after {
				continue
			}
			c.resent = true
			for _, g := range c.groups {
				if _, ok := c.known[g]; !ok {
					todo = append(todo, rs{src.req, g})
				}
			}
		}
		d.mu.Unlock()
		for _, r := range todo {
			d.resend(r.req, r.gid)
		}
	}
}

func formatSNPos(p snPosMsg) string {
	gs := make([]string, len(p.groups))
	for i, g := range p.groups {
		gs[i] = strconv.FormatUint(uint64(g), 10)
	}
	return fmt.Sprintf("%s%s:%d:%d:%d:%s", SYSTEM_SN_POS, p.id, p.gid, p.pos.sn, p.pos.idx, strings.Join(gs, ","))
}

// parseSNPos lê "SYSTEM:SN_POS:<cliente>:<sn cliente>:<grupo>:<sn>:<idx>:<g1,g2,...>".
func parseSNPos(payload string) (snPosMsg, bool) {
	f := strings.Split(strings.TrimPrefix(payload, SYSTEM_SN_POS), ":")
	if len(f) != 6 {
		return snPosMsg{}, false
	}
	gid, e1 := strconv.ParseUint(f[2], 10, 32)
	sn, e2 := strconv.ParseInt(f[3], 10, 32)
	idx, e3 := strconv.ParseInt(f[4], 10, 32)
	if e1 != nil || e2 != nil || e3 != nil {
		return snPosMsg{}, false
	}
	var groups []uint32
	for _, s := range strings.Split(f[5], ",") {
		g, err := strconv.ParseUint(s, 10, 32)
		if err != nil {
			return snPosMsg{}, false
		}
		groups = append(groups, uint32(g))
	}
	return snPosMsg{id: f[0] + ":" + f[1], groups: groups, gid: uint32(gid), pos: snPos{int32(sn), int32(idx)}}, true
}
