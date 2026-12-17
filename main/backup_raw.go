package main

import (
"encoding/json"
"os"
"path/filepath"
"regexp"

"github.com/downing/media-manager/domain/sorting"
"go.uber.org/zap"
)

var dateFolderRe = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}$`)

const backupManifestPath = ".media-manager-backed-up.json"

func backupRawFiles(logger *zap.Logger, sortingService *sorting.Service, localRawPath string) error {
	logger.Info("Starting backup of raw files")

	err := sortingService.BackupLocalRawFiles()
	if err != nil {
		return err
	}

	// Record which date-folders now exist in localRawPath into the manifest
	if err2 := updateBackupManifest(localRawPath); err2 != nil {
		logger.Warn("Failed to update backup manifest", zap.Error(err2))
	}

	logger.Info("Backup of raw files completed")
	return nil
}

func updateBackupManifest(localRawPath string) error {
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	manifestFile := filepath.Join(home, backupManifestPath)

	// Load existing manifest
	existing := map[string]bool{}
	if data, err := os.ReadFile(manifestFile); err == nil {
		var list []string
		if json.Unmarshal(data, &list) == nil {
			for _, f := range list {
				existing[f] = true
			}
		}
	}

	// Scan localRawPath for dated folders
	entries, err := os.ReadDir(localRawPath)
	if err != nil {
		return err
	}
	for _, e := range entries {
		if e.IsDir() && dateFolderRe.MatchString(e.Name()) {
			existing[e.Name()] = true
		}
	}

	// Write back as sorted list
	list := make([]string, 0, len(existing))
	for f := range existing {
		list = append(list, f)
	}

	data, err := json.MarshalIndent(list, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(manifestFile, data, 0644)
}
