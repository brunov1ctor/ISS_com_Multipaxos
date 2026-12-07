// MultiPaxos Group Management - Gerenciamento de grupos para multicast atômico.
// Multicast: só os grupos do groups.yml. Broadcast: um único grupo com todos os nós.
package orderer

import (
	"fmt"
	"io/ioutil"
	"path/filepath"
	"sort"
	"sync"
	"gopkg.in/yaml.v2"
)

type GroupID uint32

// AtomicMulticast é o registro compartilhado de quais nós pertencem a cada grupo. Os ids são só
// nomes: a posição de cada grupo nos SNs e nos buckets é a sua ordem na lista (GroupIndex).
type AtomicMulticast struct {
	mu        sync.RWMutex
	groups    map[GroupID][]int32 // grupo -> lista de IDs dos nós membros
}

// GroupConfig é o formato do arquivo groups.yml carregado por LoadGroupsFromYAML.
type GroupConfig struct {
	Groups map[GroupID][]int32 `yaml:"groups"`
}

func NewAtomicMulticast() *AtomicMulticast {
	return &AtomicMulticast{groups: make(map[GroupID][]int32)}
}

func (am *AtomicMulticast) DefineGroup(g GroupID, members ...int32) {
	am.mu.Lock()
	am.groups[g] = append([]int32{}, members...)
	am.mu.Unlock()
}

func (am *AtomicMulticast) GetGroupMembers(groupID uint32) []int32 {
	am.mu.RLock()
	defer am.mu.RUnlock()
	if members, exists := am.groups[GroupID(groupID)]; exists {
		return append([]int32{}, members...)
	}
	return nil
}

func (am *AtomicMulticast) GetDefinedGroups() []uint32 {
	am.mu.RLock()
	defer am.mu.RUnlock()
	groups := make([]uint32, 0, len(am.groups))
	for gid := range am.groups {
		groups = append(groups, uint32(gid))
	}
	sort.Slice(groups, func(i, j int) bool { return groups[i] < groups[j] })
	return groups
}

// GroupIndex retorna a posição de gid na lista ordenada de grupos e o total de grupos: o offset e
// o passo do grupo nos SNs e nos buckets. Todo nó calcula o mesmo valor (mesma lista ordenada).
func (am *AtomicMulticast) GroupIndex(gid uint32) (idx int32, total int32) {
	all := am.GetDefinedGroups()
	for i, g := range all {
		if g == gid {
			return int32(i), int32(len(all))
		}
	}
	return -1, int32(len(all))
}

func (am *AtomicMulticast) LoadGroupsFromYAML(filename string) error {
	if filename == "" {
		return fmt.Errorf("filename cannot be empty")
	}
	data, err := ioutil.ReadFile(filepath.Clean(filename))
	if err != nil {
		return fmt.Errorf("failed to read file: %w", err)
	}
	var config GroupConfig
	if err := yaml.Unmarshal(data, &config); err != nil {
		return fmt.Errorf("failed to parse YAML: %v", err)
	}
	for gid, members := range config.Groups {
		if len(members) == 0 {
			return fmt.Errorf("group %d has no members", gid)
		}
		am.DefineGroup(gid, members...)
	}
	return nil
}

func (am *AtomicMulticast) IsMember(groupID uint32, nodeID int32) bool {
	for _, m := range am.GetGroupMembers(groupID) {
		if m == nodeID { return true }
	}
	return false
}

func (am *AtomicMulticast) GetGroupLeaderForSegment(gid uint32, firstSN int32, _ int32) int32 {
	members := am.GetGroupMembers(gid)
	if len(members) == 0 { return -1 }
	return members[int(firstSN)%len(members)]
}
