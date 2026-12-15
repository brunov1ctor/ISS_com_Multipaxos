// Entrega do multicast em ordem global: cada nó entrega os logs dos seus grupos juntos, em ordem
// de SN, como o ISS entrega o log único. Os grupos decidem em paralelo; só a entrega espera.
// Cada pedido vai a um único grupo e é entregue no SN em que esse grupo o decidiu.
package orderer

import (
	"container/heap"
	"fmt"
	"sync"
	"time"

	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/config"
	pb "github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/protobufs"
)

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

// SNDeliverer junta os logs dos grupos deste nó numa única sequência por SN.
type SNDeliverer struct {
	mu     sync.Mutex
	stride int32
	next   map[uint32]int32 // menor SN ainda não decidido de cada grupo deste nó
	ready  snHeap           // itens decididos, à espera da fronteira
	out    chan []snItem

	delivered int64 // itens entregues (para o log de estado)

	adv commitSignal // dispara quando a fronteira de algum grupo avança
}

// Ahead diz se o SN sn passaria do grupo mais lento deste nó em mais de limit posições.
// Sem esse freio um grupo rápido se adianta e a entrega linear fica esperando o lento.
func (d *SNDeliverer) Ahead(sn, limit int32) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, nx := range d.next {
		if sn-nx > limit {
			return true
		}
	}
	return false
}

// Advanced devolve um canal fechado no próximo avanço de fronteira.
func (d *SNDeliverer) Advanced() <-chan struct{} { return d.adv.wait() }

// NewSNDeliverer: firstSN dá o primeiro SN de cada grupo deste nó; stride = nº de grupos de dados.
func NewSNDeliverer(firstSN map[uint32]int32, stride int32, onDeliver func([]snItem)) *SNDeliverer {
	if stride < 1 {
		stride = 1
	}
	d := &SNDeliverer{stride: stride, next: map[uint32]int32{}, out: make(chan []snItem, 65536)}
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
	go d.statusLoop()
	return d
}

// statusLoop imprime a cada 5 s a fronteira de entrega.
func (d *SNDeliverer) statusLoop() {
	for range time.Tick(5 * time.Second) {
		fmt.Printf("[SND] out=%d\n", len(d.out)) // fora da trava: mostra se a entrega está bloqueada
		d.mu.Lock()
		s := fmt.Sprintf("[SND] next=%v frontier=%d delivered=%d ready=%d",
			d.next, d.frontierLocked(), d.delivered, d.ready.Len())
		if d.ready.Len() > 0 {
			s += fmt.Sprintf(" readyMin=%v", d.ready[0].pos)
		}
		d.mu.Unlock()
		fmt.Println(s)
	}
}

// OnDecided recebe o lote decidido no SN sn do grupo gid (lotes vazios também), em ordem de SN.
func (d *SNDeliverer) OnDecided(gid uint32, sn int32, batch *pb.Batch, leader bool) {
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
			heap.Push(&d.ready, snItem{pos: snPos{sn, int32(i)}, gid: gid, leader: leader, req: req})
		}
	}
	d.next[gid] = sn + d.stride
	d.drainLocked()
	d.mu.Unlock()
	d.adv.fire()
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

// drainLocked entrega, em ordem, tudo abaixo da fronteira (menor SN não decidido entre os grupos).
func (d *SNDeliverer) drainLocked() {
	limit := snPos{d.frontierLocked(), 0}
	var out []snItem
	for d.ready.Len() > 0 && d.ready[0].pos.less(limit) {
		out = append(out, heap.Pop(&d.ready).(snItem))
	}
	if len(out) > 0 {
		d.delivered += int64(len(out))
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
