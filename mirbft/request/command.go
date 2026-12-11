package request

import (
	"encoding/base64"
	"strings"
)

// Verbos da API de cliente (clientlib), no mesmo estilo textual que o payload sintético do
// benchmark já usa ("GET K00000005", ...), só com prefixo "API" pra nunca colidir
// com esses (o benchmark nunca produz "APIPUT"/"APIGET"). Valores são
// base64-codificados no payload pra suportar bytes arbitrários sem ambiguidade com os
// espaços usados como separador de campo.
const (
	VerbPut    = "APIPUT"
	VerbGet    = "APIGET"
	VerbDelete = "APIDELETE"
)

func EncodePut(key string, value []byte) []byte {
	return []byte(VerbPut + " " + key + " " + base64.StdEncoding.EncodeToString(value))
}

func EncodeGet(key string) []byte {
	return []byte(VerbGet + " " + key)
}

func EncodeDelete(key string) []byte {
	return []byte(VerbDelete + " " + key)
}

// DecodedCommand é o resultado de decodificar um payload da API de cliente.
type DecodedCommand struct {
	Verb  string
	Key   string // APIPUT/APIGET
	Value []byte // APIPUT
}

// DecodeAPICommand reconhece um payload como um dos verbos da API de cliente, ou devolve
// ok=false pra qualquer outra coisa (inclusive todo o payload sintético do benchmark
// existente, que nunca usa esses verbos).
func DecodeAPICommand(payload []byte) (DecodedCommand, bool) {
	parts := strings.Fields(string(payload))
	if len(parts) == 0 {
		return DecodedCommand{}, false
	}
	switch parts[0] {
	case VerbPut:
		if len(parts) < 3 {
			return DecodedCommand{}, false
		}
		value, err := base64.StdEncoding.DecodeString(parts[2])
		if err != nil {
			return DecodedCommand{}, false
		}
		return DecodedCommand{Verb: VerbPut, Key: parts[1], Value: value}, true
	case VerbGet:
		if len(parts) < 2 {
			return DecodedCommand{}, false
		}
		return DecodedCommand{Verb: VerbGet, Key: parts[1]}, true
	case VerbDelete:
		if len(parts) < 2 {
			return DecodedCommand{}, false
		}
		return DecodedCommand{Verb: VerbDelete, Key: parts[1]}, true
	}
	return DecodedCommand{}, false
}
