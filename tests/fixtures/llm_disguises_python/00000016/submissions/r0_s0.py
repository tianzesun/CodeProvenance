def run():
    a = input()
    b = input()
    for idx in range(len(a)):
        if a[idx] != b[idx]:
            print(a[idx] + b[idx])
            break
    else:
        print('Nenhum')
run()
