import axios from "./axios";

// Create order
export const createOrder = async (orderData) => {
  const response = await axios.post("/api/orders", orderData);
  return response.data;
};

// Get user orders
export const getUserOrders = async (params = {}) => {
  const response = await axios.get("/api/orders/my-orders", {
    params: { limit: 50, ...params },
  });
  return response.data;
};

// Get single order
export const getOrder = async (id) => {
  const response = await axios.get(`/api/orders/${id}`);
  return response.data;
};

// Cancel order
export const cancelOrder = async (id) => {
  const response = await axios.patch(`/api/orders/${id}/cancel`);
  return response.data;
};

// Update order status (seller/admin)
export const updateOrderStatus = async (id, status) => {
  const response = await axios.patch(`/api/orders/${id}/status`, { status });
  return response.data;
};

// Get seller orders
export const getSellerOrders = async (params = {}) => {
  const response = await axios.get("/api/orders/seller/my-orders", {
    params: { limit: 50, ...params },
  });
  return response.data;
};

// Get all orders (admin)
export const getAllOrders = async (params = {}) => {
  const response = await axios.get("/api/orders/admin/all", { params });
  return response.data;
};

// Get order stats
export const getOrderStats = async () => {
  const response = await axios.get("/api/orders/admin/stats");
  return response.data;
};

// Restore stock for a cancelled order (admin)
export const restoreOrderStock = async (id) => {
  const response = await axios.post(`/api/orders/${id}/restore-stock`);
  return response.data;
};
