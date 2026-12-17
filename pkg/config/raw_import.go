package config

import (
	"os"
	"path/filepath"
	"strings"
	"time"

	"go.uber.org/zap"
)

const lastImportFilename = "last_import.txt"

func getLastImportPath() (string, error) {
	// Get the current working directory (should be the repo root)
	repoRoot, err := os.Getwd()
	if err != nil {
		return "", err
	}
	return filepath.Join(repoRoot, lastImportFilename), nil
}

// GetLastImportDate returns the time of the most recent import and the names of the files imported
// at exactly that time. The file holds the time on its first line and one file name per line after it.
func GetLastImportDate(logger *zap.Logger) (time.Time, []string, error) {
	filePath, err := getLastImportPath()
	if err != nil {
		return time.Time{}, nil, err
	}

	data, err := os.ReadFile(filePath)
	if err != nil {
		if os.IsNotExist(err) {
			logger.Debug("Last import date file does not exist, returning default date")
			return time.Date(1990, 1, 1, 0, 0, 0, 0, time.UTC), nil, nil
		}
		return time.Time{}, nil, err
	}

	timestamp, files, err := parseLastImport(string(data))
	if err != nil {
		return time.Time{}, nil, err
	}
	return timestamp, files, nil
}

func parseLastImport(data string) (time.Time, []string, error) {
	lines := strings.Split(strings.ReplaceAll(data, "\r\n", "\n"), "\n")
	timestamp, err := time.Parse(time.RFC3339, strings.TrimSpace(lines[0]))
	if err != nil {
		return time.Time{}, nil, err
	}
	var files []string
	for _, line := range lines[1:] {
		if name := strings.TrimSpace(line); name != "" {
			files = append(files, name)
		}
	}
	return timestamp, files, nil
}

func formatLastImport(t time.Time, files []string) string {
	return strings.Join(append([]string{t.Format(time.RFC3339)}, files...), "\n") + "\n"
}

// SetLastImportDate records the time of the most recent import and the names of the files imported at that time.
func SetLastImportDate(t time.Time, files []string) error {
	filePath, err := getLastImportPath()
	if err != nil {
		return err
	}

	dir := filepath.Dir(filePath)
	if err := os.MkdirAll(dir, 0755); err != nil {
		return err
	}

	return os.WriteFile(filePath, []byte(formatLastImport(t, files)), 0644)
}
