const request = require("supertest");
const jwt = require("jsonwebtoken");
const app = require("../app");
const User = require("../models/User");
const Product = require("../models/Product");
const Cart = require("../models/Cart");
const Order = require("../models/Order");

beforeEach(async () => {
  await Promise.all([
    User.deleteMany({}),
    Product.deleteMany({}),
    Cart.deleteMany({}),
    Order.deleteMany({}),
  ]);
});

const tokenFor = (user) =>
  jwt.sign({ id: user._id }, process.env.JWT_SECRET, { expiresIn: "1h" });

test("splits multi-item cart into one independent order per item with live prices", async () => {
  const customer = await User.create({
    name: "Test Customer",
    email: "cust@test.com",
    password: "password123",
    role: "customer",
    isApproved: true,
  });
  const seller1 = await User.create({
    name: "Seller One",
    email: "s1@test.com",
    password: "password123",
    role: "seller",
    isApproved: true,
  });
  const seller2 = await User.create({
    name: "Seller Two",
    email: "s2@test.com",
    password: "password123",
    role: "seller",
    isApproved: true,
  });

  const p1 = await Product.create({
    name: "Dog Food",
    description: "Healthy dog food.",
    price: 800,
    onSale: true,
    salePrice: 700,
    category: "food",
    petType: "dog",
    stock: 10,
    seller: seller1._id,
  });
  const p2 = await Product.create({
    name: "Dog Toy",
    description: "Durable chew toy.",
    price: 400,
    category: "toys",
    petType: "dog",
    stock: 5,
    seller: seller1._id,
  });
  const p3 = await Product.create({
    name: "Cat Collar",
    description: "Adjustable cat collar.",
    price: 300,
    category: "accessories",
    petType: "cat",
    stock: 8,
    seller: seller2._id,
  });

  // Intentionally store stale price on cart item p1 (should be ignored!)
  await Cart.create({
    customer: customer._id,
    items: [
      { product: p1._id, quantity: 1, price: 100 },
      { product: p2._id, quantity: 1, price: 400 },
      { product: p3._id, quantity: 2, price: 300 },
    ],
  });

  const res = await request(app)
    .post("/api/orders")
    .set("Authorization", `Bearer ${tokenFor(customer)}`)
    .send({
      shippingAddress: {
        fullName: "Test Customer",
        phone: "9876543210",
        street: "123 Test Street Lane",
        city: "Hyderabad",
        state: "Telangana",
        zipCode: "500001",
      },
      paymentMethod: "cod",
    });

  expect(res.status).toBe(201);
  expect(res.body.orders).toHaveLength(3);

  const orderNumbers = new Set(res.body.orders.map((o) => o.orderNumber));
  expect(orderNumbers.size).toBe(3);

  // Every order has strictly 1 item and free shipping (cartSubtotal = 700+400+600 = 1700 > 1000)
  for (const ord of res.body.orders) {
    expect(ord.items).toHaveLength(1);
    expect(ord.shipping).toBe(0);
  }

  // Live sale price (700) used instead of stale cart price (100)
  const foodOrder = res.body.orders.find((o) => o.items[0].name === "Dog Food");
  expect(foodOrder.items[0].price).toBe(700);
  expect(foodOrder.subtotal).toBe(700);

  // Stock atomically decremented
  expect((await Product.findById(p1._id)).stock).toBe(9);
  expect((await Product.findById(p2._id)).stock).toBe(4);
  expect((await Product.findById(p3._id)).stock).toBe(6);

  // Seller 2 updating their own order does NOT affect Seller 1's orders
  const s2Order = res.body.orders.find((o) => o.items[0].name === "Cat Collar");
  const patchRes = await request(app)
    .patch(`/api/orders/${s2Order._id}/status`)
    .set("Authorization", `Bearer ${tokenFor(seller2)}`)
    .send({ status: "shipped" });
  expect(patchRes.status).toBe(200);
  expect(patchRes.body.multiSellerOrder).toBeUndefined();

  expect((await Order.findById(foodOrder._id)).status).toBe("pending");
  expect((await Order.findById(s2Order._id)).status).toBe("shipped");
});
