package vm

import (
	"fmt"
	"math"
	"regexp"
	"strings"
	"time"

	"github.com/dop251/goja"
)

var liveDeriveOffsetAdd = regexp.MustCompile(`indexOf\("\."\)\]\+([A-Za-z0-9_$]+)\(\)\^`)

// LiveRecordOffsetAdd reads the 2026-12-22 wrapper's extra numeric term in the
// string-record offset: O = t[count-1] + helper() ^ (count+4). The helper is a
// pure numeric function generated per delivery, so it is evaluated in a
// timeout-bounded goja runtime with no host bindings.
func LiveRecordOffsetAdd(source string) (name string, value int64, present bool, err error) {
	m := liveDeriveOffsetAdd.FindStringSubmatch(source)
	if m == nil {
		return "", 0, false, nil
	}
	name = m[1]
	fn, e := liveExtractFunctionSource(source, name)
	if e != nil {
		return name, 0, true, e
	}
	v, e := liveEvalConstJS(fn)
	if e != nil {
		return name, 0, true, e
	}
	return name, v, true, nil
}

func liveExtractFunctionSource(source, name string) (string, error) {
	head := "function " + name + "("
	start := strings.Index(source, head)
	if start < 0 {
		return "", fmt.Errorf("offset helper function %s not found", name)
	}
	open := strings.Index(source[start:], "{")
	if open < 0 {
		return "", fmt.Errorf("offset helper function %s has no body", name)
	}
	open += start
	depth := 0
	var quote byte
	for i := open; i < len(source); i++ {
		c := source[i]
		if quote != 0 {
			if c == 92 { // backslash
				i++
			} else if c == quote {
				quote = 0
			}
			continue
		}
		switch c {
		case '\'', '"', '`':
			quote = c
		case '{':
			depth++
		case '}':
			depth--
			if depth == 0 {
				return source[start : i+1], nil
			}
		}
	}
	return "", fmt.Errorf("offset helper function %s has unbalanced braces", name)
}

func liveEvalConstJS(fn string) (int64, error) {
	vm := goja.New()
	timer := time.AfterFunc(750*time.Millisecond, func() { vm.Interrupt("offset-helper timeout") })
	defer timer.Stop()
	v, err := vm.RunString("(" + fn + ")()")
	if err != nil {
		return 0, fmt.Errorf("offset helper evaluation failed: %w", err)
	}
	if v == nil || goja.IsUndefined(v) || goja.IsNull(v) {
		return 0, fmt.Errorf("offset helper returned no value")
	}
	f := v.ToFloat()
	if math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, fmt.Errorf("offset helper returned non-finite value")
	}
	r := math.Round(f)
	if r < -1e9 || r > 1e9 {
		return 0, fmt.Errorf("offset helper value %v out of range", f)
	}
	return int64(r), nil
}
