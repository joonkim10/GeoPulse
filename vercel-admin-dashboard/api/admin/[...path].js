import { handleAdminRequest } from "../../lib/handler.js";

export const config = {
  api: {
    bodyParser: false,
  },
};

export default async function adminApi(req, res) {
  return handleAdminRequest(req, res);
}
