import PropTypes from 'prop-types';
import { Alert, Box, Divider, Grid, Typography } from '@mui/material';
import TestsPanel from './verification/TestsPanel';
import SverilogPanel from './verification/SverilogPanel';

function VerificationTab({ architecture, projectId, onSverilogSuccess, demoMode = false, autoTriggerKey = 0 }) {

  return (
    <Box sx={{ height: '100%', p: 2, boxSizing: 'border-box', display: 'flex', flexDirection: 'column', gap: 1.5 }}>
      {demoMode && (
        <Alert severity="info">
          Online Demo Mode: Verilator simulation tests require a local Docker runner and are disabled here. SVerilog generation is enabled on the cloud runner (recommended: 2x2 CGRA due to 512MB RAM limit).
        </Alert>
      )}
      <Grid container spacing={2} sx={{ flex: 1, minHeight: 0 }}>
        <Grid size="grow" sx={{ height: '100%', overflow: 'auto' }}>
          <Typography variant="subtitle1" fontWeight="bold" sx={{ mb: 1 }}>Tests</Typography>
          <TestsPanel projectId={projectId} demoMode={demoMode} />
        </Grid>
        <Divider orientation="vertical" flexItem />
        <Grid size="grow" sx={{ height: '100%', overflow: 'auto' }}>
          <Typography variant="subtitle1" fontWeight="bold" sx={{ mb: 1 }}>SVerilog</Typography>
          <SverilogPanel
            architecture={architecture}
            projectId={projectId}
            onSverilogSuccess={onSverilogSuccess}
            demoMode={demoMode}
            autoTriggerKey={autoTriggerKey}
          />
        </Grid>
      </Grid>
    </Box>
  );
}

VerificationTab.propTypes = {
  architecture: PropTypes.object,
  projectId: PropTypes.string,
  onSverilogSuccess: PropTypes.func,
  demoMode: PropTypes.bool,
  autoTriggerKey: PropTypes.number,
};

export default VerificationTab;
