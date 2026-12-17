package sorting

import (
	"testing"
	"time"
)

func TestFileTypeIsInListSkipsAppleDoubleFiles(t *testing.T) {
	imageTypes := []string{"CR3"}

	if fileTypeIsInList("/Volumes/card/DCIM/._0F1A1018.CR3", imageTypes) {
		t.Fatal("AppleDouble sidecar was classified as an image")
	}
	if !fileTypeIsInList("/Volumes/card/DCIM/0F1A1018.CR3", imageTypes) {
		t.Fatal("real RAW image was not classified as an image")
	}
}

func TestWasAlreadyImported(t *testing.T) {
	last := time.Date(2026, 12, 15, 15, 44, 5, 0, time.UTC)
	recorded := map[string]bool{"0F1A1000.CR3": true}

	cases := []struct {
		name string
		when time.Time
		file string
		want bool
	}{
		{"older photo", last.Add(-time.Second), "0F1A0999.CR3", true},
		{"recorded photo in the same second", last, "0F1A1000.CR3", true},
		{"unrecorded photo in the same second", last, "0F1A1001.CR3", false},
		{"newer photo", last.Add(time.Second), "0F1A1000.CR3", false},
	}
	for _, c := range cases {
		if got := wasAlreadyImported(c.when, c.file, last, recorded); got != c.want {
			t.Errorf("%s: got %v, want %v", c.name, got, c.want)
		}
	}
}
