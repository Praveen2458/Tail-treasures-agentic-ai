const User = require("../models/User");
const passport = require("passport");
const jwt = require("jsonwebtoken");
const bcrypt = require("bcryptjs");

const { getJwtSecret } = require("../config/jwt");

// JWT Expiry from environment or default
const JWT_EXPIRES_IN = process.env.JWT_EXPIRES_IN || "7d"; 

const getPrimaryClientUrl = () => {
  const raw = process.env.CLIENT_URL || "http://localhost:3000";
  // CLIENT_URL can be a comma-separated list for CORS; use the first for redirects
  return raw
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean)[0] || "http://localhost:3000";
};

const buildClientRedirect = (path, params = {}) => {
  const base = getPrimaryClientUrl();
  const url = new URL(path, base.endsWith("/") ? base : `${base}/`);
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null) return;
    url.searchParams.set(key, String(value));
  });
  return url.toString();
};

// Helper function to generate JWT token
const generateToken = (userId) => {
  return jwt.sign({ id: userId }, getJwtSecret(), { expiresIn: JWT_EXPIRES_IN });
};

exports.register = async (req, res) => {
  try {
    const {
      name,
      email,
      password,
      password2,
      role,
      phone,
      address,
      sellerInfo,
      vetInfo,
    } = req.body;

    if (!name || !email || !password || !password2) {
      return res.status(400).json({
        success: false,
        message: "Please fill in all required fields",
      });
    }

    if (password !== password2) {
      return res.status(400).json({
        success: false,
        message: "Passwords do not match",
      });
    }

    if (password.length < 6) {
      return res.status(400).json({
        success: false,
        message: "Password must be at least 6 characters",
      });
    }

    const existingUser = await User.findOne({ email: email.toLowerCase() });
    if (existingUser) {
      return res.status(400).json({
        success: false,
        message: "Email already registered",
      });
    }

    const userData = {
      name,
      email: email.toLowerCase(),
      password,
      role: role || "customer",
      phone,
      address,
    };

    if (role === "seller" && sellerInfo) {
      userData.sellerInfo = sellerInfo;
    }

    if (role === "veterinary" && vetInfo) {
      userData.vetInfo = vetInfo;
    }

    const newUser = new User(userData);
    await newUser.save();

    const requiresApproval =
      newUser.role === "seller" ||
      newUser.role === "veterinary" ||
      newUser.role === "organization";
    const isApprovedAccount = !requiresApproval || Boolean(newUser.isApproved);

    // Only issue a session JWT when the account is allowed to sign in.
    const responseBody = {
      success: true,
      message: isApprovedAccount
        ? "Registration successful"
        : "Registration successful. Your account is pending approval.",
      user: newUser,
    };
    if (isApprovedAccount) {
      responseBody.token = generateToken(newUser._id);
    }

    return res.status(201).json(responseBody);
  } catch (error) {
    console.error("Registration error:", error);
    res.status(500).json({
      success: false,
      message: "Error during registration",
      error: error.message,
    });
  }
};

exports.login = async (req, res) => {
  try {
    const { email, password } = req.body;

    // Validate input
    if (!email || !password) {
      return res.status(400).json({
        success: false,
        message: "Please provide email and password",
      });
    }

    // Find user by email (include password for comparison)
    const user = await User.findOne({ email: email.toLowerCase() });

    if (!user) {
      return res.status(401).json({
        success: false,
        message: "No user found with that email",
      });
    }

    if (
      (user.role === "seller" ||
        user.role === "veterinary" ||
        user.role === "organization") &&
      !user.isApproved
    ) {
      return res.status(401).json({
        success: false,
        message: "Your account is pending approval. Please wait for admin approval.",
      });
    }

    const isMatch = await user.comparePassword(password);

    if (!isMatch) {
      return res.status(401).json({
        success: false,
        message: "Incorrect password",
      });
    }

    const token = generateToken(user._id);

    const userResponse = user.toJSON();

    return res.json({
      success: true,
      message: "Login successful",
      user: userResponse,
      token: token, 
    });
  } catch (error) {
    console.error("Login error:", error);
    return res.status(500).json({
      success: false,
      message: "Error during login",
      error: error.message,
    });
  }
};

// OAuth success handler: issues a JWT and redirects to the frontend callback route.
// The frontend will store the token and call /api/auth/current.
exports.oauthSuccessRedirect = (req, res) => {
  try {
    const user = req.user;

    if (!user) {
      return res.redirect(
        buildClientRedirect("/login", {
          oauth: "failed",
          message: "Authentication failed. Please try again.",
        })
      );
    }

    if (
      (user.role === "seller" ||
        user.role === "veterinary" ||
        user.role === "organization") &&
      !user.isApproved
    ) {
      return res.redirect(
        buildClientRedirect("/login", {
          oauth: "pending",
          message:
            "Your account is pending approval. Please wait for admin approval.",
        })
      );
    }

    const token = generateToken(user._id);
    const oauthRedirectPath = process.env.OAUTH_REDIRECT_PATH || "/oauth/callback";

    return res.redirect(
      buildClientRedirect(oauthRedirectPath, {
        token,
        provider: "google",
      })
    );
  } catch (error) {
    console.error("OAuth redirect error:", error);
    return res.redirect(
      buildClientRedirect("/login", {
        oauth: "failed",
        message: "Authentication failed. Please try again.",
      })
    );
  }
};

exports.logout = (req, res) => {
  return res.json({
    success: true,
    message: "Logout successful",
  });
};

exports.getCurrentUser = (req, res) => {
  if (req.user) {
    return res.json({
      success: true,
      user: req.user,
    });
  }

  return res.status(401).json({
    success: false,
    message: "Not authenticated",
  });
};

exports.getProfile = async (req, res) => {
  try {
    const user = await User.findById(req.user.id).select("-password");

    if (!user) {
      return res.status(404).json({
        success: false,
        message: "User not found",
      });
    }

    res.json({
      success: true,
      user: user,
    });
  } catch (error) {
    res.status(500).json({
      success: false,
      message: "Error fetching profile",
      error: error.message,
    });
  }
};

exports.updateProfile = async (req, res) => {
  try {
    const { name, phone, address, sellerInfo, vetInfo } = req.body;

    const updateData = {
      name,
      phone,
      address,
      updatedAt: Date.now(),
    };

    if (req.user.role === "seller" && sellerInfo) {
      updateData.sellerInfo = sellerInfo;
    }

    if (req.user.role === "veterinary" && vetInfo) {
      updateData.vetInfo = vetInfo;
    }

    if (req.file) {
      updateData.profileImage =
        req.file.cloudinaryUrl || `/uploads/users/${req.file.filename}`;
    }

    const updatedUser = await User.findByIdAndUpdate(req.user.id, updateData, {
      new: true,
      runValidators: true,
    }).select("-password");

    res.json({
      success: true,
      message: "Profile updated successfully",
      user: updatedUser,
    });
  } catch (error) {
    res.status(500).json({
      success: false,
      message: "Error updating profile",
      error: error.message,
    });
  }
};

exports.changePassword = async (req, res) => {
  try {
    const { currentPassword, newPassword, confirmPassword } = req.body;

    if (!currentPassword || !newPassword || !confirmPassword) {
      return res.status(400).json({
        success: false,
        message: "Please provide all required fields",
      });
    }

    if (newPassword !== confirmPassword) {
      return res.status(400).json({
        success: false,
        message: "New passwords do not match",
      });
    }

    if (newPassword.length < 6) {
      return res.status(400).json({
        success: false,
        message: "Password must be at least 6 characters",
      });
    }

    const user = await User.findById(req.user.id);

    const isMatch = await user.comparePassword(currentPassword);
    if (!isMatch) {
      return res.status(400).json({
        success: false,
        message: "Current password is incorrect",
      });
    }

    user.password = newPassword;
    await user.save();

    res.json({
      success: true,
      message: "Password changed successfully",
    });
  } catch (error) {
    res.status(500).json({
      success: false,
      message: "Error changing password",
      error: error.message,
    });
  }
};

exports.deleteAccount = async (req, res) => {
  try {
    const userId = req.user.id;

    await User.findByIdAndDelete(userId);

    return res.json({
      success: true,
      message: "Account deleted successfully",
    });
  } catch (error) {
    res.status(500).json({
      success: false,
      message: "Error deleting account",
      error: error.message,
    });
  }
};
