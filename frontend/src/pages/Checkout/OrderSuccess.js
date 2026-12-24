import React, { useEffect } from "react";
import { useDispatch, useSelector } from "react-redux";
import { useParams, Link } from "react-router-dom";
import { getOrder } from "../../redux/slices/orderSlice";

const OrderSuccess = () => {
  const { id } = useParams();
  const dispatch = useDispatch();
  const { order, lastCreatedOrders, isLoading } = useSelector((state) => state.orders);

  useEffect(() => {
    if (id) {
      dispatch(getOrder(id));
    }
  }, [dispatch, id]);

  const createdList =
    Array.isArray(lastCreatedOrders) &&
    lastCreatedOrders.length > 0 &&
    lastCreatedOrders.some((o) => o._id === id)
      ? lastCreatedOrders
      : order
      ? [order]
      : [];

  if (isLoading && createdList.length === 0) {
    return (
      <div className="container py-5 text-center">
        <div className="spinner-border text-success" role="status">
          <span className="visually-hidden">Loading...</span>
        </div>
      </div>
    );
  }

  if (createdList.length === 0) {
    return (
      <div className="container py-5 text-center">
        <div className="spinner-border text-success" role="status">
          <span className="visually-hidden">Loading...</span>
        </div>
      </div>
    );
  }

  const grandTotal = createdList.reduce((sum, o) => sum + (o.total || 0), 0);

  return (
    <div className="container py-5 text-center" style={{ minHeight: '70vh' }} >
      <div className="card border-0 shadow-sm mx-auto" style={{ maxWidth: 640 }}>
        <div className="card-body p-5">
          <div className="mb-3">
            <div className="rounded-circle bg-success bg-opacity-10 d-inline-flex align-items-center justify-content-center mb-3" style={{ width: '80px', height: '80px' }}>
              <i className="bi bi-check-lg text-success" style={{ fontSize: '2.5rem' }}></i>
            </div>
          </div>
          <h3 className="card-title fw-bold mb-2">
            {createdList.length > 1
              ? `Thank you! ${createdList.length} orders placed 🎉`
              : "Thank you for your order! 🎉"}
          </h3>
          <p className="text-muted mb-4">
            {createdList.length > 1
              ? "Each item has its own unique order ID so sellers can fulfill and update them independently."
              : "Your order has been placed successfully."}
          </p>
          <div className="bg-light rounded-3 p-3 mb-4 text-start">
            {createdList.map((o, idx) => (
              <div
                key={o._id || o.orderNumber || idx}
                className={idx < createdList.length - 1 ? "border-bottom pb-2 mb-2" : ""}
              >
                <p className="mb-1">
                  <strong>Order #:</strong>{" "}
                  {o.orderNumber || o._id?.slice(-8)}
                </p>
                {o.items?.[0]?.name && (
                  <p className="mb-1 small text-muted">
                    {o.items[0].name} × {o.items[0].quantity || 1}
                  </p>
                )}
                <div className="d-flex justify-content-between align-items-center">
                  <span className="small">
                    <strong>Amount:</strong> ₹{(o.total || 0).toFixed(2)}
                  </span>
                  <span className="badge bg-warning text-uppercase rounded-pill">
                    {o.status}
                  </span>
                </div>
              </div>
            ))}
            {createdList.length > 1 && (
              <div className="border-top pt-2 mt-2 d-flex justify-content-between">
                <strong>Combined Total</strong>
                <strong>₹{grandTotal.toFixed(2)}</strong>
              </div>
            )}
          </div>
          <p className="mb-4 text-muted small">We have sent the order details to your email.</p>
          <div className="d-flex justify-content-center gap-3">
            <Link to="/orders" className="btn btn-primary rounded-pill px-4">
              <i className="bi bi-bag me-1"></i>View My Orders
            </Link>
            <Link to="/products" className="btn btn-outline-primary rounded-pill px-4">
              <i className="bi bi-arrow-right me-1"></i>Continue Shopping
            </Link>
          </div>
        </div>
      </div>
    </div>
  );
};

export default OrderSuccess;
