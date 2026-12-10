import { useRef } from 'react';
import { Box, Button, Chip, FormControl, IconButton, MenuItem, Select, Tooltip, Typography } from '@mui/material';
import PlayArrowIcon from '@mui/icons-material/PlayArrow';
import UploadFileIcon from '@mui/icons-material/UploadFile';
import PropTypes from 'prop-types';
import MainCanvas from './MainCanvas';
import SidePanel from './SidePanel';

function DesignTab({
  architecture,
  selection,
  onSelectionChange,
  onPropertyChange,
  onApplyAIConfig,
  mappingInfo,
  disabled,
  onCompileAndMap,
  selectedBenchmarkNames = [],
  availableBenchmarkNames = [],
  currentBenchmark = '',
  onSelectBenchmark,
  customKernel = null,
  onUploadCustomKernel,
  onClearCustomKernel
}) {
  const fileInputRef = useRef(null);
  const dropdownValue =
    currentBenchmark && availableBenchmarkNames.includes(currentBenchmark)
      ? currentBenchmark
      : selectedBenchmarkNames[0] || availableBenchmarkNames[0] || 'fir';
  const canCompile = !disabled && Boolean(customKernel || selectedBenchmarkNames.length > 0 || dropdownValue) && Boolean(onCompileAndMap);
  const benchmarkSummary =
    customKernel
      ? customKernel.filename
      : selectedBenchmarkNames.length > 0 ? selectedBenchmarkNames.join(', ') : dropdownValue;

  const handleFileChange = (e) => {
    const file = e.target.files?.[0];
    if (file && onUploadCustomKernel) {
      onUploadCustomKernel(file);
    }
    e.target.value = '';
  };

  return (
    <Box
      sx={{
        height: '100%',
        width: '100%',
        display: 'flex',
        overflow: 'hidden'
      }}
    >
      {/* Canvas Area - 70% */}
      <Box
        sx={{
          flex: '0 0 70%',
          height: '100%',
          position: 'relative',
          overflow: 'hidden'
        }}
      >
        <MainCanvas
          architecture={architecture}
          selection={selection}
          onSelectionChange={onSelectionChange}
        />
      </Box>

      {/* Side Panel - 30% */}
      <Box
        sx={{
          flex: '0 0 30%',
          height: '100%',
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
          borderLeft: '1px solid',
          borderColor: 'divider'
        }}
      >
        <Box sx={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
          <SidePanel
            architecture={architecture}
            selection={selection}
            onPropertyChange={onPropertyChange}
            onApplyAIConfig={onApplyAIConfig}
            mappingInfo={mappingInfo}
            disabled={disabled}
          />
        </Box>

        {onCompileAndMap && (
          <Box
            sx={{
              p: 1.5,
              borderTop: '1px solid',
              borderColor: 'divider',
              bgcolor: 'rgba(148, 163, 184, 0.08)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 1
            }}
          >
            {customKernel ? (
              <Chip
                size="small"
                color="secondary"
                label={`Custom: ${customKernel.filename}`}
                onDelete={disabled ? undefined : onClearCustomKernel}
                sx={{ maxWidth: 165 }}
              />
            ) : availableBenchmarkNames.length > 0 && onSelectBenchmark ? (
              <FormControl size="small" sx={{ minWidth: 96, flex: 1 }} disabled={disabled}>
                <Select
                  value={dropdownValue}
                  onChange={(e) => onSelectBenchmark(e.target.value)}
                  displayEmpty
                  aria-label="Select kernel to compile and map"
                  sx={{ fontSize: '0.82rem', height: 34 }}
                >
                  {availableBenchmarkNames.map((name) => (
                    <MenuItem key={name} value={name} sx={{ fontSize: '0.85rem' }}>
                      {name.toUpperCase()}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            ) : (
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography
                  variant="caption"
                  sx={{ color: 'text.secondary', display: 'block', lineHeight: 1.2 }}
                >
                  Benchmarks
                </Typography>
                <Typography
                  variant="body2"
                  noWrap
                  title={benchmarkSummary}
                  sx={{ color: 'text.primary', fontWeight: 500 }}
                >
                  {benchmarkSummary}
                </Typography>
              </Box>
            )}
            {onUploadCustomKernel && (
              <>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".c,.cpp,.cc,.cxx,.mlir"
                  style={{ display: 'none' }}
                  onChange={handleFileChange}
                />
                <Tooltip title="Upload custom .c / .cpp / .mlir kernel (function name must contain 'kernel' for C/C++)">
                  <span>
                    <IconButton
                      size="small"
                      disabled={disabled}
                      onClick={() => fileInputRef.current?.click()}
                      aria-label="Upload custom kernel"
                    >
                      <UploadFileIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </>
            )}
            <Tooltip
              title={
                !customKernel && selectedBenchmarkNames.length === 0
                  ? 'Select a benchmark or upload a custom kernel first'
                  : 'Save architecture, compile & map, and jump to 2. Mapping'
              }
            >
              <span>
                <Button
                  variant="contained"
                  size="small"
                  disabled={!canCompile}
                  onClick={onCompileAndMap}
                  startIcon={<PlayArrowIcon />}
                  sx={{ whiteSpace: 'nowrap' }}
                >
                  Compile &amp; Map
                </Button>
              </span>
            </Tooltip>
          </Box>
        )}
      </Box>
    </Box>
  );
}

DesignTab.propTypes = {
  architecture: PropTypes.object,
  selection: PropTypes.object,
  onSelectionChange: PropTypes.func.isRequired,
  onPropertyChange: PropTypes.func.isRequired,
  onApplyAIConfig: PropTypes.func,
  mappingInfo: PropTypes.object,
  disabled: PropTypes.bool,
  onCompileAndMap: PropTypes.func,
  selectedBenchmarkNames: PropTypes.arrayOf(PropTypes.string),
  availableBenchmarkNames: PropTypes.arrayOf(PropTypes.string),
  currentBenchmark: PropTypes.string,
  onSelectBenchmark: PropTypes.func,
  customKernel: PropTypes.shape({
    name: PropTypes.string,
    filename: PropTypes.string,
    content: PropTypes.string
  }),
  onUploadCustomKernel: PropTypes.func,
  onClearCustomKernel: PropTypes.func
};

export default DesignTab;
