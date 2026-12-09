def main():
    a = input()
    b = input()
    diff = None
    for ca, cb in zip(a, b):
        if ca != cb:
            diff = ca + cb
            break
    print(diff if diff is not None else 'Nenhum')
main()
