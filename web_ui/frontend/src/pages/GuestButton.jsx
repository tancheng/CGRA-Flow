import { useState } from 'react';
import { Button } from '@mui/material';
import PropTypes from 'prop-types';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';

function GuestButton({ onError, sx, ...props }) {
  const navigate = useNavigate();
  const { signInAsGuest } = useAuth();
  const [loading, setLoading] = useState(false);

  const handleClick = async () => {
    setLoading(true);
    const { error } = await signInAsGuest();
    if (error) {
      onError?.('Guest sign-in is unavailable right now. Please try again later.');
      setLoading(false);
      return;
    }
    navigate('/dashboard', { replace: true });
  };

  return (
    <Button onClick={handleClick} disabled={loading} sx={sx} {...props}>
      {loading ? 'Starting demo...' : 'Try as Guest'}
    </Button>
  );
}

GuestButton.propTypes = {
  onError: PropTypes.func,
  sx: PropTypes.object
};

export default GuestButton;
