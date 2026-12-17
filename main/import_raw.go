package main

import (
	"fmt"

	"github.com/downing/media-manager/domain/sorting"
	"github.com/downing/media-manager/pkg/config"
	"go.uber.org/zap"
)

func importRawFiles(logger *zap.Logger, sortingService *sorting.Service) error {
	logger.Info("Starting import of raw files")

	lastImportDate, lastImportedFiles, err := config.GetLastImportDate(logger)
	if err != nil {
		return fmt.Errorf("failed to get last import date: %w", err)
	}
	logger.Info("Last import date retrieved", zap.Time("last_import_date", lastImportDate), zap.Strings("last_imported_files", lastImportedFiles))

	newestTime, newestFiles, err := sortingService.ImportRawFiles(lastImportDate, lastImportedFiles)
	if err != nil {
		return fmt.Errorf("failed to import raw files: %w", err)
	}

	// Only update last_import.txt if we actually imported something.
	// If newestTime is zero (nothing new to import), preserve the existing date
	// so the next run doesn't re-import everything.
	if newestTime.IsZero() {
		logger.Info("No new files imported, last import date unchanged")
	} else {
		// More files from the same second as the previous import: keep the earlier names too.
		if newestTime.Equal(lastImportDate) {
			newestFiles = append(append([]string{}, lastImportedFiles...), newestFiles...)
		}
		err = config.SetLastImportDate(newestTime, newestFiles)
		if err != nil {
			return fmt.Errorf("failed to set last import date: %w", err)
		}
		logger.Info("Last import date updated", zap.Time("new_last_import_date", newestTime), zap.Strings("files", newestFiles))
	}

	logger.Info("Import of raw files completed")
	return nil
}
