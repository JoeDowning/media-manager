package config

import (
	"reflect"
	"testing"
	"time"
)

func TestLastImportRoundTrip(t *testing.T) {
	when := time.Date(2026, 12, 15, 15, 44, 5, 0, time.FixedZone("", 3600))
	files := []string{"0F1A1000.CR3", "0F1A1001.CR3"}

	gotTime, gotFiles, err := parseLastImport(formatLastImport(when, files))
	if err != nil {
		t.Fatal(err)
	}
	if !gotTime.Equal(when) || !reflect.DeepEqual(gotFiles, files) {
		t.Fatalf("got %v %v, want %v %v", gotTime, gotFiles, when, files)
	}
}

func TestParseLastImportAcceptsTheOldTimeOnlyFormat(t *testing.T) {
	gotTime, gotFiles, err := parseLastImport("2026-12-15T15:44:05+01:00")
	if err != nil {
		t.Fatal(err)
	}
	if gotTime.IsZero() || len(gotFiles) != 0 {
		t.Fatalf("got %v %v", gotTime, gotFiles)
	}
}
