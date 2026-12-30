# Chuyển từ Python Linch sang

[Bản gốc tiếng Anh](../../usage/compat.md)

Một ứng dụng viết cho `linch` chạy được trên kernel Rust chỉ bằng cách đổi một
dòng import:

```python
from linch_rust.compat import Agent  # was: from linch import Agent
```

```bash
pip install 'linch-rust[compat]'
```

`compat` cần `linch` mới hơn 3.2.0; bản cũ hơn sẽ lỗi ngay lúc import, kèm thông
báo nói rõ điều đó.

## Phần nào chạy ở đâu

| Trong process của bạn, bởi `linch` | Trong `linch-server`, bởi kernel Rust |
|---|---|
| Provider, tool, hook, permission, session và kho lưu của chúng, option, structured output, retry, event | Một run được bao nhiêu lượt, thứ tự và mức song song của các lời gọi tool trong mỗi batch, loop guard |

`Agent` là lớp con của `linch.Agent` và nhận đúng các tham số đó. Các đối tượng
provider, tool, hook và các phép kiểm tra `isinstance` trên event giữ nguyên, và
run vẫn thấy context variable của nơi gọi nó.

Đây là cách để chuyển sang, không phải cách để chạy nhanh hơn: mỗi quyết định là
vài message qua pipe, khoảng 2 ms một lượt với server bản debug. Muốn dùng run bền
vững, tool và kho lưu của chính kernel, hãy viết agent dưới dạng
[config](./agent.md).

## Khác biệt

- `run_store` bị từ chối bằng `ConfigError`: các run này không bền vững.
- Hook `PreToolUse` và bước kiểm tra permission của một lời gọi chạy khi kernel bắt
  đầu lời gọi đó, không chạy trước cho cả batch. Mỗi lời gọi cần hỏi gửi
  `PermissionRequestEvent` riêng.
- Chỉ các lời gọi của tool có `scope="read"` và `parallel=True` chạy cùng nhau. Tool
  có `parallel` là một hàm thì chạy một mình.
- Loop guard đếm các lời gọi giống nhau trong 50 lời gọi gần nhất, và một lời gọi
  write hoặc exec thành công với input mới làm các lời gọi khác được đếm lại từ đầu.
- Vòng lặp riêng của subagent vẫn là vòng lặp Python.

## Process server

Các run đang chạy trong cùng một event loop dùng chung một process con
`linch-server`. Nó khởi động cùng run đầu tiên và thoát khi run cuối cùng kết thúc.
Muốn giữ một server, hãy truyền vào một [`Server`](./server.md) đã khởi động; bạn là
người đóng nó:

```python
async with Server() as server:
    agent = Agent(model="...", provider=provider, server=server)
```
