const getJwtSecret = () => {
  const secret = process.env.JWT_SECRET;
  if (!secret || !String(secret).trim()) {
    throw new Error(
      "JWT_SECRET environment variable is required and has no insecure fallback."
    );
  }
  return secret;
};

module.exports = { getJwtSecret };
