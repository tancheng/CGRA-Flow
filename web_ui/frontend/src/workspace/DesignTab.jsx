import { Box, Button, FormControl, MenuItem, Select, Tooltip, Typography } from '@mui/material';
import PlayArrowIcon from '@mui/icons-material/PlayArrow';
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
  onSelectBenchmark
}) {
  const canCompile = !disabled && selectedBenchmarkNames.length > 0 && Boolean(onCompileAndMap);
  const benchmarkSummary =
    selectedBenchmarkNames.length > 0 ? selectedBenchmarkNames.join(', ') : 'None selected';
  const dropdownValue =
    currentBenchmark && availableBenchmarkNames.includes(currentBenchmark)
      ? currentBenchmark
      : selectedBenchmarkNames[0] || availableBenchmarkNames[0] || '';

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
              gap: 1.5
            }}
          >
            {availableBenchmarkNames.length > 0 && onSelectBenchmark ? (
              <FormControl size="small" sx={{ minWidth: 110, flex: 1 }} disabled={disabled}>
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
            <Tooltip
              title={
                selectedBenchmarkNames.length === 0
                  ? 'Select at least one benchmark first'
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
  onSelectBenchmark: PropTypes.func
};

export default DesignTab;
